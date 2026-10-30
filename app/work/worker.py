"""The loop that actually does the work.

Reads `pending` decisions best-first, encodes into scratch, verifies, and only
then installs. Everything dangerous is gated, and every gate fails closed.

The order of the safety checks is the design:

1. **Is this still the file we planned for?** Size and mtime are compared
   against the database, and the file is re-probed from scratch. A plan can be
   days old; an *arr upgrade that swapped an SDR release for an HDR one in the
   meantime must not be encoded against the old facts.
2. **Is it still allowed?** The protection rule is re-evaluated against the
   fresh probe, not trusted from the decision row. This is the check that stops
   an HDR grade being flattened to 8-bit SDR.
3. **Is there room?** Free space on the library volume has to stay above the
   floor, and scratch has to hold the output with headroom.
4. **Encode**, into scratch. The original is not touched.
5. **Verify.** Structure always, sampled VMAF for anything re-encoded.
6. **Install**, and only now delete -- and only if the config says so.

`safety.dry_run` prints the commands and stops. `--execute` overrides it, so a
run can be started without editing config.yaml on a NAS that has no git. It
does **not** override `delete_original_on_success`: starting work is a command
you can type, but authorising deletion stays a deliberate edit to the config.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.db import Database
from app.guard import arr_notify
from app.plan.rules import DOWNSCALE, ENCODE, REMUX
from app.scan.probe import (
    PROBE_VERSION,
    MediaInfo,
    ProbeError,
    probe,
    resolution_tier,
)
from app.work import schedule, swap, verify
from app.work.ffmpeg_cmd import (
    VideoSpec,
    build_encode_command,
    build_remux_command,
    is_hardware,
)
from app.work.streams import build_stream_plan

GB = 1024**3

# How long to allow an encode before calling it hung, relative to the estimate.
# Generous: the estimate is the thing being validated, and killing a job that
# was merely slower than predicted wastes everything it had done.
TIMEOUT_FACTOR = 5
MIN_TIMEOUT_S = 3600

# ffmpeg exits 251 (-EIO) when the iGPU hangs mid-encode and i915 resets the
# video engine -- `dmesg` shows "Resetting vcs0 after gpu hang" a few seconds
# later. The file is fine: fifteen of these in five days, and re-encoding the
# span that died succeeded every time. So it earns one more go, after a pause
# for the reset to finish, instead of a `failed` that nobody ever revisits.
GPU_HANG_EXIT = 251
GPU_HANG_RETRIES = 1
GPU_HANG_PAUSE_S = 60


@dataclass
class JobResult:
    decision_id: int
    file_id: int
    path: str
    action: str
    ok: bool = False
    error: str | None = None
    saved_bytes: int = 0
    cpu_seconds: float = 0.0
    vmaf_mean: float | None = None
    original_deleted: bool = False
    note: str = ""


@dataclass
class WorkerStats:
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    deleted: int = 0
    saved_bytes: int = 0
    elapsed_s: float = 0.0
    stopped_because: str = ""
    hit_delete_ceiling: bool = False
    # Held outputs a human approved or rejected on /review, acted on mid-run.
    # Counted apart from `succeeded`, which means "encoded in this run" and is
    # what the estimator is scored against.
    installed: int = 0
    discarded: int = 0
    results: list[JobResult] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"  attempted  {self.attempted}",
            f"  succeeded  {self.succeeded}",
            f"  failed     {self.failed}",
            f"  reclaimed  {self.saved_bytes / GB:,.2f} GB",
            f"  originals deleted {self.deleted}",
        ]
        if self.installed or self.discarded:
            lines.append(f"  from review: {self.installed} installed, "
                         f"{self.discarded} discarded")
        if self.elapsed_s:
            lines.append(f"  elapsed    {self.elapsed_s / 3600:.2f}h")
        if self.stopped_because:
            lines.append(f"  stopped:   {self.stopped_because}")
        return "\n".join(lines)


# ------------------------------------------------------------------ selection


def next_decision(
    db: Database, exclude: set[int] | None = None, *, allow_software: bool = True
):
    """The best remaining job. Ordering was settled by the planner.

    `exclude` exists for dry runs: they change no state, so without it the same
    decision comes back every time and the loop never ends.

    `allow_software` is off outside the night window. A keeper on libx265 is
    six to ten hours; starting one at nine in the morning means it is still
    running at teatime, on the one CPU the box has. Stepping over it and taking
    the next hardware job keeps the daytime hour useful, and the keeper gets
    picked up the same night. This is why `decision.encoder` is a column: the
    query has to be able to ask.
    """
    clauses = ["d.state = 'pending'", "mf.missing = 0"]
    params: list = []
    if exclude:
        clauses.append(f"d.id NOT IN ({','.join('?' * len(exclude))})")
        params.extend(exclude)
    if not allow_software:
        clauses.append("(d.encoder IS NULL OR d.encoder NOT LIKE 'lib%')")
    return db.one(
        f"""
        SELECT d.*, mf.path, mf.size_bytes, mf.mtime, mf.duration_s,
               mf.v_width, mf.v_height, mf.library_root, t.kind AS title_kind
        FROM decision d
        JOIN media_file mf ON mf.id = d.file_id
        LEFT JOIN title t ON t.id = d.title_id
        WHERE {' AND '.join(clauses)}
        ORDER BY d.priority DESC
        LIMIT 1
        """,
        params,
    )


def pending_software(db: Database) -> int:
    """Keepers waiting for a night window. Reported, never silently skipped."""
    return db.scalar(
        "SELECT COUNT(*) FROM decision WHERE state='pending' AND encoder LIKE 'lib%'"
    ) or 0


def _detail(row) -> dict:
    try:
        return json.loads(row["detail_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


# ------------------------------------------------------------------ preflight


@dataclass
class Preflight:
    ok: bool
    info: MediaInfo | None = None
    error: str | None = None
    permanent: bool = False   # true when re-planning will not help


def preflight(db: Database, config, row) -> Preflight:
    source = Path(row["path"])

    if not source.exists():
        return Preflight(False, error="file no longer exists on disk", permanent=True)

    stat = source.stat()
    if stat.st_size != row["size_bytes"] or abs(stat.st_mtime - row["mtime"]) > 1.0:
        return Preflight(
            False,
            error=(
                "file changed on disk since it was planned; rescan and re-plan "
                "before encoding it"
            ),
            permanent=True,
        )

    try:
        info = probe(source, config.ffprobe)
    except ProbeError as exc:
        return Preflight(False, error=f"re-probe failed: {exc}", permanent=True)

    # Re-check protection against what is on disk right now, never against the
    # decision row. This is the check that cannot be allowed to go stale.
    from app.plan.rules import FileFacts

    facts = FileFacts.from_media_info(info)
    if facts.is_protected:
        return Preflight(
            False,
            error=(
                f"re-probe says {info.hdr_type}: protected content is never "
                f"rewritten. The plan is stale or the file was replaced."
            ),
            permanent=True,
        )

    free = swap.free_bytes(source.parent)
    if free < config.safety.min_free_bytes:
        return Preflight(
            False,
            error=(
                f"only {free / GB:.0f} GB free on the library volume, below the "
                f"{config.safety.min_free_bytes / GB:.0f} GB floor"
            ),
        )

    needed = int(stat.st_size * config.safety.scratch_headroom_factor)
    scratch = Path(config.scratch_dir)
    scratch.mkdir(parents=True, exist_ok=True)
    if swap.free_bytes(scratch) < needed:
        return Preflight(
            False,
            error=(
                f"scratch needs {needed / GB:.1f} GB for this job and does not "
                f"have it"
            ),
        )

    return Preflight(True, info=info)


# ------------------------------------------------------------------ running


def with_progress(cmd: list[str]) -> list[str]:
    """Ask ffmpeg for machine-readable progress on stdout.

    `-progress` writes `key=value` lines, which is far less fragile to parse
    than the carriage-return status line on stderr.
    """
    return [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]


# What ffmpeg says on its way out is the muxer's byte count, the last progress
# line and "Conversion failed!" -- never why. The cause is a line or two above,
# tagged with the component that gave up.
_ERROR_HINTS = ("error", "fail", "impossible", "invalid", "cannot", "unable",
                "not implemented", "hang")


def ffmpeg_error_summary(stderr: str | None, *, limit: int = 450) -> str:
    """The lines of ffmpeg's stderr that explain a failure, joined into one."""
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    telling = [
        l for l in lines
        if any(h in l.lower() for h in _ERROR_HINTS) and l != "Conversion failed!"
    ]
    picked = telling[-4:] or lines[-3:]
    return " | ".join(picked)[:limit]


def _run_with_progress(
    cmd: list[str], *, timeout: int, nice: int = 0, on_progress=None
) -> tuple[int, str, float]:
    """Run ffmpeg, reporting progress as it goes. Returns (rc, stderr, seconds).

    stderr goes to a temporary file, never a pipe. We read stdout to the end
    before we look at stderr, so a piped stderr deadlocks the pair the moment
    ffmpeg writes more than the 64K pipe buffer: it blocks part-way through the
    banner, we block waiting for progress that can no longer come. A source with
    a few dozen streams dumps more than that before it even opens the output --
    the first real remux hung there, with the output file never created.
    """
    preexec = None
    if nice and hasattr(os, "nice"):
        def preexec() -> None:  # pragma: no cover - POSIX only
            os.nice(nice)

    started = time.monotonic()
    errors = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    process = subprocess.Popen(
        with_progress(cmd),
        stdout=subprocess.PIPE,
        stderr=errors,
        text=True,
        preexec_fn=preexec,
    )

    # The loop below only notices the deadline between progress lines, so an
    # ffmpeg that goes quiet has to be killed from outside it. Without this the
    # timeout is only enforced on a process that is still talking.
    expired = threading.Event()

    def _expire() -> None:  # pragma: no cover - timing dependent
        expired.set()
        process.kill()

    watchdog = threading.Timer(timeout, _expire)
    watchdog.daemon = True
    watchdog.start()

    killed = ""
    out_time_s = 0.0
    try:
        for line in process.stdout or []:
            key, _, value = line.strip().partition("=")
            if key == "out_time_ms" and value.isdigit():
                out_time_s = int(value) / 1_000_000
                if on_progress:
                    on_progress(out_time_s)
            if time.monotonic() - started > timeout:
                process.kill()
                killed = f"killed after {timeout}s"
                break
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        killed = f"timed out after {timeout}s"
    finally:
        watchdog.cancel()
        if process.stdout:
            process.stdout.close()

    elapsed = time.monotonic() - started
    if expired.is_set() and not killed:
        killed = f"timed out after {timeout}s"
    if killed:
        errors.close()
        return -1, killed, elapsed

    errors.seek(0)
    stderr = errors.read()
    errors.close()
    return process.returncode, stderr, elapsed


def build_command(row, info: MediaInfo, config, *, dest: Path, threads: int):
    """The ffmpeg command for this decision, plus what it will keep."""
    detail = _detail(row)
    plan = build_stream_plan(info, config)

    if row["action"] == REMUX:
        cmd = build_remux_command(
            ffmpeg=config.ffmpeg, source=Path(row["path"]), dest=dest,
            audio_args=plan.args,
        )
        return cmd, plan, None

    encoder = detail.get("encoder") or "hevc_vaapi"
    spec = VideoSpec(
        encoder=encoder,
        quality=float(detail.get("quality") or 24),
        target_height=detail.get("target_height"),
        preset=config.encoder.x265_preset,
        # Measured by Phase 0, carried through the plan. Defaults true only
        # because a plan written before this existed has nothing to say.
        hw_decode=bool(detail.get("hw_decode", True)),
    )
    cmd = build_encode_command(
        ffmpeg=config.ffmpeg,
        source=Path(row["path"]),
        dest=dest,
        spec=spec,
        vaapi_device=config.encoder.vaapi_device,
        audio_args=plan.args,
        threads=None if is_hardware(encoder) else threads,
    )
    return cmd, plan, spec


def run_decision(
    db: Database, config, row, *, window, dry_run: bool, progress=None
) -> JobResult:
    result = JobResult(
        decision_id=row["id"], file_id=row["file_id"], path=row["path"],
        action=row["action"],
    )
    source = Path(row["path"])
    detail = _detail(row)

    check = preflight(db, config, row)
    if not check.ok:
        result.error = check.error
        # A dry run reports what it found and writes nothing, including this.
        if not dry_run:
            _fail(db, row, check.error or "preflight failed", permanent=check.permanent)
        return result

    info = check.info
    scratch = Path(config.scratch_dir) / "encoding"
    scratch.mkdir(parents=True, exist_ok=True)
    dest = scratch / (source.stem + swap.OUTPUT_SUFFIX)
    dest.unlink(missing_ok=True)

    cmd, stream_plan, spec = build_command(
        row, info, config, dest=dest, threads=window.threads
    )

    if dry_run:
        result.ok = True
        result.note = "dry run"
        if progress:
            progress(f"    would run: {' '.join(cmd)}")
            progress(f"    {stream_plan.summary}")
        return result

    timeout = max(MIN_TIMEOUT_S, int((row["est_cpu_seconds"] or 0) * TIMEOUT_FACTOR))

    attempt = 0
    while True:
        attempt += 1
        job_id = _start_job(db, row, cmd, dest, attempts=attempt)

        def report(seconds: float, job_id: int = job_id) -> None:
            if info.duration_s > 0:
                pct = min(100.0, 100.0 * seconds / info.duration_s)
                db.execute("UPDATE job SET progress_pct=? WHERE id=?", (pct, job_id))

        code, stderr, elapsed = _run_with_progress(
            cmd, timeout=timeout, nice=window.nice, on_progress=report
        )
        result.cpu_seconds += elapsed

        if code == 0:
            break

        message = f"encode failed ({code}): {ffmpeg_error_summary(stderr)}"
        dest.unlink(missing_ok=True)
        retry = code == GPU_HANG_EXIT and attempt <= GPU_HANG_RETRIES
        _finish_job(db, job_id, "failed", elapsed, error=message)
        if not retry:
            _fail(db, row, message)
            result.error = message
            return result
        if progress:
            progress(f"      GPU hang ({code}); retrying in {GPU_HANG_PAUSE_S}s")
        _sleep(GPU_HANG_PAUSE_S)

    # --- verification -------------------------------------------------------
    if progress:
        progress("    verifying ...")

    expect_codec = None if row["action"] == REMUX else "hevc"
    structure = verify.check_structure(
        info, dest, ffprobe=config.ffprobe,
        expect_codec=expect_codec,
        expect_height=detail.get("target_height"),
        expect_audio_tracks=len(stream_plan.kept_audio) or None,
    )

    quality = None
    if structure.ok and row["action"] in (ENCODE, DOWNSCALE):
        target = detail.get("target_vmaf") or (
            config.quality.movie_vmaf
            if (row["title_kind"] or "").lower() == "movie"
            else config.quality.tv_vmaf
        )
        quality = verify.check_quality(
            source, dest, source=info, config=config, target_vmaf=float(target),
            work_dir=Path(config.scratch_dir) / "vmaf",
            target_height=detail.get("target_height"),
            threads=max(1, window.threads // 2),
            progress=progress,
        )

    verdict = verify.merge(structure, quality)
    result.vmaf_mean = verdict.vmaf_mean

    if not verdict.ok:
        held = swap.quarantine(dest, Path(config.scratch_dir), verdict.summary)
        message = verdict.summary + (f" (kept at {held})" if held else "")
        _finish_job(db, job_id, "failed", elapsed, error=message,
                    vmaf=_vmaf_json(verdict))
        _fail(db, row, message)
        result.error = message
        return result

    # --- install ------------------------------------------------------------
    installed = swap.install(
        dest, source,
        delete_original=config.safety.delete_original_on_success,
    )
    if not installed.ok:
        _finish_job(db, job_id, "failed", elapsed, error=installed.error)
        _fail(db, row, installed.error or "install failed")
        result.error = installed.error
        return result

    out_bytes = (verdict.out_info.size_bytes if verdict.out_info else 0)
    result.ok = True
    result.saved_bytes = max(0, info.size_bytes - out_bytes)
    result.original_deleted = installed.original_deleted
    result.note = (
        f"kept at {installed.final_path}" if not installed.original_deleted
        else f"replaced {source.name}"
    )
    if not installed.original_deleted and config.safety.review_dir:
        review = swap.copy_for_review(
            installed.final_path, Path(config.safety.review_dir)
        )
        result.note += (
            f", copy to watch at {review}" if review
            else f" (could not copy it to {config.safety.review_dir})"
        )

    _finish_job(db, job_id, "done", elapsed, vmaf=_vmaf_json(verdict))
    _record_outcome(db, job_id, row, info, verdict, installed, elapsed)

    # Tell the *arr the file changed under it, if it has been asked to care.
    # Only once the original is really gone: while outputs are being held in
    # scratch the library file is still the one the *arr already knows about.
    if installed.original_deleted:
        arr_notify.notify_replaced(config, installed.final_path, progress=progress)

    if installed.original_deleted and verdict.out_info and installed.final_path:
        _adopt_output(db, row["file_id"], installed.final_path, verdict.out_info)
        # The intent has been carried out. `outcome` is the permanent record;
        # leaving the decision behind would stop this path being planned again
        # if a future release replaces the file.
        db.execute("DELETE FROM decision WHERE id=?", (row["id"],))
    else:
        # Encoded and verified, but `delete_original_on_success` is off, so the
        # output is sitting in scratch. `held` rather than `done`: turning
        # deletion on later should install these, not re-encode them.
        db.execute("UPDATE decision SET state='held' WHERE id=?", (row["id"],))

    return result


# ------------------------------------------------------------------ the loop


_sleep = time.sleep  # patched out by the tests


def _acquire_lock(config):
    """One worker at a time, across every container on the box.

    The always-on worker and a hand-typed `app work` would otherwise both run
    `reclaim_stale` at startup, and the second would mark the first one's live
    job as interrupted and hand it out again. The lock file sits in the config
    bind mount, which both see. Returns the open handle -- the lock lasts as
    long as it does -- or None if another worker holds it.
    """
    handle = open(Path(config.config_dir) / "worker.lock", "a")
    try:
        import fcntl
    except ImportError:  # Windows, where only the tests run
        return handle
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def run(
    db: Database,
    config,
    *,
    limit: int | None = None,
    execute: bool = False,
    ignore_schedule: bool = False,
    wait_for_streams: bool = False,
    reload=None,
    yield_when=None,
    progress=print,
) -> WorkerStats:
    """Work through the queue until the window, the queue or a ceiling stops it.

    `wait_for_streams` pauses while someone is watching and carries on when
    they stop, instead of ending the run. Until it existed, one person watching
    television at eight in the evening cost the whole 22:00-07:00 window.

    `reload` is called before each job for a fresh config, so an always-on
    worker notices config.yaml edits -- turning deletion on, say -- without a
    restart. If it raises, the config already in hand is kept.

    `yield_when` is asked between jobs; True ends the run so the caller can do
    something that must not overlap an encode, like the nightly rescan.
    """
    lock = _acquire_lock(config)
    if lock is None:
        stats = WorkerStats()
        stats.stopped_because = "another worker is already running"
        return stats
    try:
        return _run(
            db, config, limit=limit, execute=execute,
            ignore_schedule=ignore_schedule, wait_for_streams=wait_for_streams,
            reload=reload, yield_when=yield_when, progress=progress,
        )
    finally:
        lock.close()


def _run(
    db: Database, config, *, limit, execute, ignore_schedule, wait_for_streams,
    reload, progress, yield_when=None,
) -> WorkerStats:
    stats = WorkerStats()
    started = time.monotonic()
    dry_run = config.safety.dry_run and not execute
    deletes = 0
    seen: set[int] = set()
    paused_since: float | None = None

    reclaimed = reclaim_stale(db)
    if reclaimed and progress:
        progress(f"  recovered {reclaimed} decision(s) left mid-flight by an "
                 f"interrupted run")

    while limit is None or stats.attempted < limit:
        if reload:
            try:
                config = reload()
            except Exception as exc:  # a half-saved config.yaml must not stop work
                if progress:
                    progress(f"  config reload failed, keeping the old one: {exc}")
            dry_run = config.safety.dry_run and not execute

        if ignore_schedule:
            # --now is an explicit override of the schedule, so it overrides the
            # night-only rule for software encodes too: you asked for full width.
            #
            # It does NOT override the stream check, and must not: an encode
            # started here fights Plex for /dev/dri and the disks, which is the
            # one thing the whole schedule exists to prevent. The help text has
            # promised "still pauses for streams" from the start; until this was
            # fixed the code built its window directly and never asked.
            paused, reason = schedule.someone_is_watching(config)
            window = (
                schedule.WorkWindow(False, 0, 0, reason, paused=True)
                if paused
                else schedule.WorkWindow(
                    True, config.schedule.night_threads, 0, "schedule ignored",
                    is_night=True,
                )
            )
        else:
            window = schedule.may_work_now(config)
        if not window.working:
            if window.paused and wait_for_streams:
                if paused_since is None:
                    paused_since = time.monotonic()
                    if progress:
                        progress(f"  paused: {window.reason}; asking again every "
                                 f"{config.schedule.plex_poll_seconds}s")
                _sleep(config.schedule.plex_poll_seconds)
                continue
            stats.stopped_because = window.reason
            break
        if paused_since is not None:
            if progress:
                minutes = (time.monotonic() - paused_since) / 60
                progress(f"  resumed after {minutes:.0f} min: {window.reason}")
            paused_since = None

        if yield_when is not None and yield_when():
            stats.stopped_because = "yielding for the nightly library refresh"
            break

        # Anything approved on /review since the last pass. This sits inside the
        # window check on purpose: installing is a multi-gigabyte copy off
        # scratch onto the media volume, so it has to yield to Plex exactly the
        # way an encode does. It sits *above* the review cap so that approving
        # is what releases a worker the cap has stopped -- which is the whole
        # point of the button.
        if not dry_run:
            done = install_approved(db, config, progress=progress)
            # With deletion on nothing waits for a human, so whatever is still
            # held -- encoded before the switch was flipped, or brought back by
            # --recheck-quarantine -- goes in the same way instead of sitting
            # in scratch until somebody remembers `--install-held`.
            if config.safety.delete_original_on_success:
                held = install_held(db, config, progress=progress)
                for name in ("attempted", "succeeded", "failed", "deleted",
                             "saved_bytes"):
                    setattr(done, name, getattr(done, name) + getattr(held, name))
            discarded = discard_rejected(db, config, progress=progress)
            if done.attempted or discarded:
                stats.installed += done.succeeded
                stats.discarded += discarded
                stats.saved_bytes += done.saved_bytes
                stats.deleted += done.deleted
                deletes += done.deleted
                if progress:
                    parts = []
                    if done.succeeded:
                        parts.append(f"installed {done.succeeded} waiting "
                                     f"({done.saved_bytes / GB:.2f} GB reclaimed)")
                    if done.failed:
                        parts.append(f"{done.failed} would not install")
                    if discarded:
                        parts.append(f"discarded {discarded} rejected")
                    if parts:
                        progress(f"  review: {', '.join(parts)}")

        if deletes >= config.safety.max_deletes_per_run:
            stats.hit_delete_ceiling = True
            stats.stopped_because = (
                f"hit the {config.safety.max_deletes_per_run}-delete ceiling for "
                f"one run"
            )
            break

        cap = config.safety.max_held
        if cap and not dry_run and not config.safety.delete_original_on_success:
            held = db.scalar("SELECT COUNT(*) FROM decision WHERE state='held'") or 0
            if held >= cap:
                stats.stopped_because = (
                    f"{held} output(s) are waiting for review "
                    f"(safety.max_held is {cap})"
                )
                break

        row = next_decision(
            db, seen if dry_run else None, allow_software=window.is_night
        )
        if row is None:
            waiting = 0 if window.is_night else pending_software(db)
            stats.stopped_because = (
                f"nothing pending that can run now; {waiting} keeper(s) are "
                f"waiting for the night window"
                if waiting else "nothing pending"
            )
            break
        if dry_run:
            seen.add(row["id"])

        stats.attempted += 1
        if progress:
            saved = (row["est_saved_bytes"] or 0) / GB
            progress(
                f"\n  [{stats.attempted}] {row['action']} {Path(row['path']).name}\n"
                f"      {saved:.2f} GB expected, {window.reason}"
            )

        result = run_decision(
            db, config, row, window=window, dry_run=dry_run, progress=progress
        )
        stats.results.append(result)

        if result.ok:
            stats.succeeded += 1
            stats.saved_bytes += result.saved_bytes
            if result.original_deleted:
                stats.deleted += 1
                deletes += 1
            if progress and not dry_run:
                progress(
                    f"      done: {result.saved_bytes / GB:.2f} GB saved"
                    + (f", VMAF {result.vmaf_mean:.1f}" if result.vmaf_mean else "")
                    + f" -- {result.note}"
                )
        else:
            stats.failed += 1
            if progress:
                progress(f"      FAILED: {result.error}")

    stats.elapsed_s = time.monotonic() - started
    if dry_run and not stats.stopped_because:
        stats.stopped_because = "dry run"
    return stats


# ------------------------------------------------------------------ db writes


def _start_job(
    db: Database, row, cmd: list[str], dest: Path, *, attempts: int = 1
) -> int:
    db.execute("UPDATE decision SET state='running' WHERE id=?", (row["id"],))
    db.execute(
        "INSERT INTO job (decision_id, state, attempts, cmd, scratch_path, started_at) "
        "VALUES (?,'running',?,?,?,?)",
        (row["id"], attempts, " ".join(cmd), str(dest), time.time()),
    )
    return db.scalar("SELECT last_insert_rowid()")


def _finish_job(
    db: Database, job_id: int, state: str, seconds: float, *,
    error: str | None = None, vmaf: str | None = None,
) -> None:
    db.execute(
        "UPDATE job SET state=?, ended_at=?, cpu_seconds=?, error=?, vmaf_json=?, "
        "progress_pct=? WHERE id=?",
        (state, time.time(), seconds, error, vmaf,
         100.0 if state == "done" else None, job_id),
    )


def _fail(db: Database, row, message: str, *, permanent: bool = False) -> None:
    """Take a decision out of the queue, in one of two different ways.

    A *stale plan* -- the file moved, changed, or turned out to be protected on
    re-probe -- goes back to `skipped`, which the planner regenerates. Nothing
    is wrong with the file; the plan was simply out of date, and the next plan
    will look at it again with fresh facts.

    A real *failure* -- the encode died, verification said no -- sticks as
    `failed`, which the planner preserves. A file that failed verification must
    not quietly climb back to the top of a queue that is months long.
    `app work --retry-failed` clears those deliberately.
    """
    state = "skipped" if permanent else "failed"
    db.execute(
        "UPDATE decision SET state=?, reason=? WHERE id=?",
        (state, message[:500], row["id"]),
    )


def _vmaf_json(verdict) -> str | None:
    if verdict.vmaf_mean is None:
        return None
    return json.dumps({
        "mean": verdict.vmaf_mean, "min": verdict.vmaf_min,
        "p1": verdict.vmaf_p1, "samples": verdict.samples,
    })


def _outcome_shape(row, info, detail: dict) -> tuple[str, str]:
    """(content class, the resolution the encode actually ran at).

    The output tier, not the source tier: a 4K file downscaled to 1080p is a
    1080p encode and belongs with the other 1080p encodes when the estimator is
    calibrated. Conflating the two is how the first benchmark projection came
    out 1.75x optimistic.
    """
    kind = (row["title_kind"] or "").lower()
    if kind == "movie":
        content_class = "movie"
    elif kind in ("show", "episode"):
        content_class = "tv"
    else:
        content_class = (
            "movie" if "movie" in (row["library_root"] or "").lower() else "tv"
        )

    if detail.get("target_height") == 1080:
        resolution = "1080p"
    else:
        resolution = resolution_tier(info.v_width, info.v_height)
    return content_class, resolution


def _record_outcome(db: Database, job_id, row, info, verdict, installed, seconds) -> None:
    """The permanent record of one job, and the raw material for calibration.

    It carries the estimate beside the measurement and the model that produced
    it, so `app calibrate` can correct each model separately. It also outlives
    the decision, which the worker deletes on success -- that used to cascade
    and take this row with it.
    """
    out_bytes = verdict.out_info.size_bytes if verdict.out_info else 0
    detail = _detail(row)
    content_class, resolution = _outcome_shape(row, info, detail)
    db.execute(
        "INSERT INTO outcome (job_id, file_path, action, before_bytes, after_bytes, "
        " saved_bytes, est_saved_bytes, cpu_seconds, est_cpu_seconds, vmaf_min, "
        " vmaf_mean, original_deleted, completed_at, est_out_bytes, estimate_basis, "
        " profile, encoder, content_class, resolution, duration_s) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            job_id, row["path"], row["action"], info.size_bytes, out_bytes,
            info.size_bytes - out_bytes, row["est_saved_bytes"], seconds,
            row["est_cpu_seconds"], verdict.vmaf_min, verdict.vmaf_mean,
            1 if installed.original_deleted else 0, time.time(),
            row["est_out_bytes"], row["estimate_basis"], row["profile"],
            detail.get("encoder"), content_class, resolution, info.duration_s,
        ),
    )


def _mark_installed(db: Database, job_id) -> bool:
    """Flip an existing outcome to "the original is gone". True if there was one.

    Installing a held output is not a second job, it is the end of the first
    one. The measurement worth keeping -- what the encode cost, what it
    produced, what it scored -- was taken when the encode ran and cannot be
    taken again here, because by now the source has been replaced. So the row
    is updated rather than a new one written.
    """
    row = db.one("SELECT id FROM outcome WHERE job_id=?", (job_id,))
    if row is None:
        return False
    db.execute(
        "UPDATE outcome SET original_deleted=1, completed_at=? WHERE id=?",
        (time.time(), row["id"]),
    )
    return True


def _adopt_output(db: Database, file_id: int, path: Path, info: MediaInfo) -> None:
    """Point the database at the file we just wrote.

    Without this the scanner would report the old path as missing and the new
    one as new, and the file would lose its identity and its history until the
    next identify run.
    """
    stat = path.stat()
    row = info.to_row()
    db.execute(
        "UPDATE media_file SET path=?, size_bytes=?, mtime=?, probe_version=?, "
        " probed_at=?, container=?, duration_s=?, bitrate=?, v_codec=?, v_profile=?, "
        " v_bit_depth=?, v_width=?, v_height=?, v_bitrate=?, v_fps=?, hdr_type=?, "
        " audio_json=?, subs_json=?, last_seen=? "
        "WHERE id=?",
        (
            str(path), stat.st_size, stat.st_mtime, PROBE_VERSION, time.time(),
            row["container"], row["duration_s"], row["bitrate"], row["v_codec"],
            row["v_profile"], row["v_bit_depth"], row["v_width"], row["v_height"],
            row["v_bitrate"], row["v_fps"], row["hdr_type"], row["audio_json"],
            row["subs_json"], time.time(), file_id,
        ),
    )


def reclaim_stale(db: Database) -> int:
    """Recover decisions a killed worker left marked `running`.

    Only one worker runs at a time, so anything still `running` when a new one
    starts is the wreckage of an interrupted run, not a live job. Its scratch
    output is incomplete and worthless; the decision goes back in the queue.
    """
    stale = db.query("SELECT id FROM decision WHERE state='running'")
    if not stale:
        return 0
    db.execute(
        "UPDATE job SET state='interrupted', ended_at=? WHERE state='running'",
        (time.time(),),
    )
    db.execute("UPDATE decision SET state='pending' WHERE state='running'")
    return len(stale)


def install_held(db: Database, config, *, progress=print) -> WorkerStats:
    """Install outputs that were encoded and verified but never installed.

    This is the second half of the trial-batch flow. The first batch runs with
    `delete_original_on_success` off, so the outputs pile up in scratch for you
    to watch on the TVs. Once you are happy and turn deletion on, this installs
    what is already there rather than spending those hours again.

    The structural checks are re-run first -- the file has been sitting on disk
    and may have been touched -- but not VMAF, which passed at encode time and
    is recorded on the job row.
    """
    stats = WorkerStats()
    if not config.safety.delete_original_on_success:
        stats.stopped_because = (
            "delete_original_on_success is off, so there is nowhere to install to"
        )
        return stats
    return _install_outputs(db, config, state="held", progress=progress)


def install_approved(db: Database, config, *, progress=print) -> WorkerStats:
    """Install the outputs a human ticked off on /review, and only those.

    Deliberately not gated on `delete_original_on_success`. That flag is the
    blanket permission -- "install everything you verify, without asking" -- and
    approving one file is a narrower, better-informed permission than the flag
    can express. Requiring both would mean turning the blanket on to act on the
    specific, which is precisely the window this page exists to close: the
    worker re-reads config before every job, so a batch install used to mean a
    few minutes during which a *newly finished* encode could delete an original
    nobody had watched. A row marked `approved` was watched. Nothing else moves.
    """
    return _install_outputs(db, config, state="approved", progress=progress)


def _install_outputs(
    db: Database, config, *, state: str, progress=print
) -> WorkerStats:
    stats = WorkerStats()
    rows = db.query(
        """
        SELECT d.*, mf.path, mf.size_bytes, mf.library_root, j.scratch_path,
               j.id AS job_id, t.kind AS title_kind
        FROM decision d
        JOIN media_file mf ON mf.id = d.file_id
        JOIN job j ON j.decision_id = d.id AND j.state = 'done'
        LEFT JOIN title t ON t.id = d.title_id
        WHERE d.state = ?
        ORDER BY d.priority DESC
        """,
        (state,),
    )

    # Say what is about to happen before the first multi-gigabyte copy starts,
    # not after the last one finishes. Installing 19 approved outputs is an hour
    # of silent disk work otherwise, and silence from the one operation that
    # deletes originals reads as a hung worker.
    if progress and rows:
        total = sum(row["size_bytes"] or 0 for row in rows)
        progress(f"  installing {len(rows)} {state} output(s), "
                 f"{total / GB:,.1f} GB of originals to replace ...")
    for row in rows:
        stats.attempted += 1
        output = Path(row["scratch_path"] or "")
        source = Path(row["path"])
        if not output.exists():
            db.execute(
                "UPDATE decision SET state='pending', reason=? WHERE id=?",
                ("held output is gone from scratch; re-encode it", row["id"]),
            )
            stats.failed += 1
            continue

        try:
            info = probe(source, config.ffprobe)
        except ProbeError as exc:
            stats.failed += 1
            _fail(db, row, f"source will not probe: {exc}", permanent=True)
            continue

        structure = verify.check_structure(
            info, output, ffprobe=config.ffprobe,
            expect_codec=None if row["action"] == REMUX else "hevc",
        )
        if not structure.ok:
            stats.failed += 1
            _fail(db, row, f"held output no longer verifies: {structure.summary}")
            continue

        installed = swap.install(output, source, delete_original=True)
        if not installed.ok:
            stats.failed += 1
            _fail(db, row, installed.error or "install failed")
            continue

        # Installed, so the copy made for watching is now a duplicate of a
        # library file sitting inside the media share.
        if config.safety.review_dir:
            try:
                (Path(config.safety.review_dir) / output.name).unlink(missing_ok=True)
            except OSError:
                pass

        out_bytes = structure.out_info.size_bytes if structure.out_info else 0
        stats.succeeded += 1
        stats.saved_bytes += max(0, info.size_bytes - out_bytes)
        stats.deleted += 1 if installed.original_deleted else 0
        if progress:
            progress(f"  installed {source.name} "
                     f"({(info.size_bytes - out_bytes) / GB:.2f} GB)")

        # The encode already wrote this job's outcome; this only finishes it.
        # Writing a second row would double the reclaimed total on /activity and
        # hand the estimator two votes for one file -- with the duplicate
        # carrying no encode time and no VMAF, because neither can be measured
        # from here.
        if not _mark_installed(db, row["job_id"]):
            _record_outcome(db, row["job_id"], row, info, structure, installed, 0.0)
        if installed.original_deleted and installed.final_path:
            arr_notify.notify_replaced(config, installed.final_path, progress=progress)
        if installed.final_path:
            _adopt_output(db, row["file_id"], installed.final_path, structure.out_info)
        db.execute("DELETE FROM decision WHERE id=?", (row["id"],))

    return stats


@dataclass
class RecheckStats:
    examined: int = 0
    recovered: int = 0
    still_failing: int = 0
    missing: int = 0
    saved_bytes: int = 0

    def summary(self) -> str:
        return (
            f"  examined       {self.examined}\n"
            f"  recovered      {self.recovered}  "
            f"({self.saved_bytes / GB:,.2f} GB of encoding rescued)\n"
            f"  still failing  {self.still_failing}\n"
            f"  gone           {self.missing}"
        )


def recheck_quarantined(db: Database, config, *, progress=print) -> RecheckStats:
    """Re-verify outputs a since-fixed verifier threw away, without re-encoding.

    A verification bug does not damage anything -- the output is quarantined,
    not deleted, and the original is untouched -- but the CPU that produced it
    is gone unless the file can be judged again. Seven files in the 2026-09 tier
    were rejected by a duration check that compared a picture length on one side
    with a container length on the other; they are still on disk and still good.

    Anything that passes now re-enters the normal flow as `held`, which means it
    appears on /review for a human rather than installing itself. A re-check is
    not an approval.
    """
    stats = RecheckStats()
    rows = db.query(
        """
        SELECT d.*, mf.path, mf.size_bytes, j.id AS job_id, j.error,
               j.scratch_path, t.kind AS title_kind
        FROM decision d
        JOIN media_file mf ON mf.id = d.file_id
        JOIN job j ON j.decision_id = d.id AND j.state = 'failed'
        LEFT JOIN title t ON t.id = d.title_id
        WHERE d.state = 'failed'
        ORDER BY d.priority DESC
        """
    )

    quarantine_dir = Path(config.scratch_dir) / "quarantine"
    for row in rows:
        # The quarantine path is recorded in the error text, and the file keeps
        # its name; prefer the recorded path and fall back to the name.
        name = Path(row["scratch_path"] or row["path"]).name
        candidate = quarantine_dir / name
        if not candidate.exists():
            stats.missing += 1
            continue

        stats.examined += 1
        try:
            info = probe(Path(row["path"]), config.ffprobe)
        except ProbeError as exc:
            stats.still_failing += 1
            if progress:
                progress(f"  {name}: source will not probe: {exc}")
            continue

        detail = json.loads(row["detail_json"] or "{}")
        structure = verify.check_structure(
            info, candidate, ffprobe=config.ffprobe,
            expect_codec=None if row["action"] == REMUX else "hevc",
            expect_height=detail.get("target_height"),
        )
        if not structure.ok:
            stats.still_failing += 1
            if progress:
                progress(f"  {name}: still fails -- {structure.summary}")
            continue

        # Structure only re-runs the cheap checks. An encode that never got as
        # far as VMAF has no score, and a score is the thing a human leans on
        # when approving, so pay for it now rather than show a dash on /review.
        quality = None
        if row["action"] in (ENCODE, DOWNSCALE):
            target = detail.get("target_vmaf") or (
                config.quality.movie_vmaf
                if (row["title_kind"] or "").lower() == "movie"
                else config.quality.tv_vmaf
            )
            if progress:
                progress(f"  {name}: structure is sound, scoring it ...")
            quality = verify.check_quality(
                Path(row["path"]), candidate, source=info, config=config,
                target_vmaf=float(target),
                work_dir=Path(config.scratch_dir) / "vmaf",
                target_height=detail.get("target_height"),
                threads=max(1, config.schedule.night_threads // 2),
                progress=None,
            )

        verdict = verify.merge(structure, quality)
        if not verdict.ok:
            stats.still_failing += 1
            if progress:
                progress(f"  {name}: {verdict.summary}")
            continue

        # Back where a held output lives, so install and review find it by the
        # same path everything else uses.
        encoding_dir = Path(config.scratch_dir) / "encoding"
        encoding_dir.mkdir(parents=True, exist_ok=True)
        restored = encoding_dir / name
        try:
            candidate.replace(restored)
        except OSError as exc:
            stats.still_failing += 1
            if progress:
                progress(f"  {name}: could not move it back: {exc}")
            continue

        out_bytes = verdict.out_info.size_bytes if verdict.out_info else 0
        stats.recovered += 1
        stats.saved_bytes += max(0, row["size_bytes"] - out_bytes)

        db.execute(
            "UPDATE job SET state='done', error=NULL, scratch_path=?, vmaf_json=? "
            "WHERE id=?",
            (str(restored), _vmaf_json(verdict), row["job_id"]),
        )
        db.execute(
            "UPDATE decision SET state='held', reason=? WHERE id=?",
            ("re-verified after a verifier fix; never re-encoded", row["id"]),
        )
        if config.safety.review_dir:
            copy = swap.copy_for_review(restored, Path(config.safety.review_dir))
            if progress:
                progress(f"  {name}: recovered"
                         + (f", copy to watch at {copy}" if copy else ""))
        elif progress:
            progress(f"  {name}: recovered")

    return stats


def discard_rejected(db: Database, config, *, progress=print) -> int:
    """Throw away outputs a human turned down on /review. Returns how many.

    The original was never touched -- these outputs have been sitting in scratch
    the whole time -- so rejecting costs nothing but the encode, and the file on
    the volume is the one it always was. The decision is left `rejected` rather
    than deleted so the planner does not queue the same encode again tonight and
    present the same bad output tomorrow.
    """
    rows = db.query(
        """
        SELECT d.id, j.scratch_path FROM decision d
        LEFT JOIN job j ON j.decision_id = d.id AND j.state = 'done'
        WHERE d.state = 'rejected_pending'
        """
    )
    for row in rows:
        for path in _review_copies(config, row["scratch_path"]):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                if progress:
                    progress(f"  could not remove {path}: {exc}")
        db.execute(
            "UPDATE decision SET state='rejected', reason=? WHERE id=?",
            ("turned down on review; the original was never replaced", row["id"]),
        )
    return len(rows)


def _review_copies(config, scratch_path: str | None) -> list[Path]:
    """The output in scratch and the watchable copy made beside the library."""
    if not scratch_path:
        return []
    output = Path(scratch_path)
    paths = [output]
    if config.safety.review_dir:
        paths.append(Path(config.safety.review_dir) / output.name)
    return paths


def retry_failed(db: Database) -> int:
    """Put failed decisions back in the queue. Returns how many."""
    count = db.scalar("SELECT COUNT(*) FROM decision WHERE state='failed'") or 0
    db.execute("UPDATE decision SET state='pending' WHERE state='failed'")
    return count
