"""Find new media once a night, so the always-on worker never runs dry.

Until this existed the queue only grew when someone typed `app scan` and then
`app plan`. A file Sonarr dropped in on Tuesday sat unencoded until then.

Once per night window the worker yields between jobs, walks the libraries,
probes what is new or changed, and rebuilds the plan. The walk only stats
files and the probe only touches what changed, so on a settled library this is
minutes, not the hours of the first scan.

It does not run `app identify`: that asks Plex and the *arrs about every file.
A new file it has not identified is still planned. It falls back to its
library root for movie vs tv and is left out of the per-title cap until the
next hand-run identify.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from app.db import Database
from app.plan import planner
from app.plan.profiles import resolve_ladder
from app.scan import index
from app.work import schedule

KV_KEY = "library_refreshed_at"

# "Once a night" without tracking which night: the window is at most a day
# long, so twelve hours since the last refresh means this is a new one.
MIN_GAP_S = 12 * 3600


@dataclass
class RefreshResult:
    scanned: bool = False
    planned: bool = False
    lines: list[str] = field(default_factory=list)


def due(db: Database, config, now: datetime | None = None) -> bool:
    if not config.schedule.nightly_refresh or not config.libraries:
        return False
    now = now or datetime.now()
    if not schedule.is_night(now, config.schedule):
        return False
    last = float(db.get_kv(KV_KEY) or 0)
    return now.timestamp() - last >= MIN_GAP_S


def run(db: Database, config, *, now: datetime | None = None) -> RefreshResult:
    """Scan, then re-plan. Never raises: a failed refresh must not stop the worker.

    The attempt is recorded before it starts, so a scan that fails is not
    retried every five minutes until the morning.
    """
    now = now or datetime.now()
    db.set_kv(KV_KEY, str(now.timestamp()))
    result = RefreshResult(lines=["  nightly refresh: scanning for new media"])
    lines = result.lines

    # Review copies are finished outputs. Inside a library they would be
    # scanned, planned and encoded again, every night, with nobody watching.
    review = config.safety.review_dir
    if review and any(review.is_relative_to(root) for root in config.libraries):
        lines.append(f"  nightly refresh: off, because safety.review_dir {review} "
                     f"is inside a library")
        return result

    try:
        stats = index.scan(db, config)
    except Exception as exc:
        lines.append(f"  nightly refresh: scan failed, queue left as it was: {exc}")
        return result
    result.scanned = True
    lines.append(stats.summary())

    # A guard trip means a share looked unmounted. Re-planning against half a
    # library is harmless, but it is the wrong night to trust the walk.
    if stats.seen == 0 or stats.skipped_guard:
        lines.append("  nightly refresh: the walk looked wrong, so the plan was "
                     "left alone")
        return result
    if not (stats.added or stats.changed or stats.marked_missing or stats.restored):
        lines.append("  nightly refresh: nothing new, plan left alone")
        return result

    ladder = resolve_ladder(config)
    if ladder.provisional:
        # build() would rewrite every pending decision as provisional, which
        # the worker refuses to run: one missing profiles.yaml would empty
        # the queue.
        lines.append("  nightly refresh: no quality ladder, so the plan was "
                     "left alone. Run the benchmark.")
        return result

    started = time.time()
    try:
        plan = planner.build(db, config, ladder=ladder)
    except Exception as exc:
        lines.append(f"  nightly refresh: re-plan failed, queue left as it was: {exc}")
        return result
    result.planned = True
    lines.append(plan.summary())
    lines.append(f"  nightly refresh: re-planned in {time.time() - started:.0f}s")
    return result
