from datetime import datetime
from pathlib import Path

import pytest

from app.config import Config
from app.db import Database
from app.plan import planner
from app.plan.profiles import Ladder
from app.scan import index
from app.scan.index import ScanStats
from app.work import refresh, schedule, worker

NIGHT = datetime(2026, 10, 3, 23, 30)
DAY = datetime(2026, 10, 3, 14, 0)


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "work.db")


@pytest.fixture
def config(tmp_path):
    config = Config(config_dir=tmp_path, scratch_dir=tmp_path / "scratch")
    config.libraries = [tmp_path / "media" / "tv"]
    return config


@pytest.fixture
def calls(monkeypatch):
    """Stub the scan and the plan; record what ran."""
    calls = {"scan": 0, "plan": 0, "stats": ScanStats(seen=10, added=1)}

    def fake_scan(db, config):
        calls["scan"] += 1
        return calls["stats"]

    def fake_build(db, config, ladder):
        calls["plan"] += 1
        return planner.PlanStats()

    monkeypatch.setattr(index, "scan", fake_scan)
    monkeypatch.setattr(planner, "build", fake_build)
    monkeypatch.setattr(refresh, "resolve_ladder", lambda c: Ladder([]))
    return calls


class TestDue:
    def test_due_at_night_when_never_run(self, db, config):
        assert refresh.due(db, config, NIGHT)

    def test_never_during_the_day(self, db, config):
        assert not refresh.due(db, config, DAY)

    def test_once_per_night(self, db, config, calls):
        refresh.run(db, config, now=NIGHT)
        later = NIGHT.replace(hour=23, minute=59)
        assert not refresh.due(db, config, later)
        assert refresh.due(db, config, datetime(2026, 10, 4, 23, 30))

    def test_can_be_turned_off(self, db, config):
        config.schedule.nightly_refresh = False
        assert not refresh.due(db, config, NIGHT)

    def test_nothing_to_scan_without_libraries(self, db, config):
        config.libraries = []
        assert not refresh.due(db, config, NIGHT)


class TestRun:
    def test_new_files_are_planned(self, db, config, calls):
        result = refresh.run(db, config, now=NIGHT)
        assert (calls["scan"], calls["plan"]) == (1, 1)
        assert result.planned

    def test_a_quiet_library_is_not_replanned(self, db, config, calls):
        calls["stats"] = ScanStats(seen=10, unchanged=10)
        refresh.run(db, config, now=NIGHT)
        assert calls["plan"] == 0

    def test_an_unmounted_share_is_not_replanned(self, db, config, calls):
        calls["stats"] = ScanStats(seen=3, added=1, skipped_guard=["looks unmounted"])
        result = refresh.run(db, config, now=NIGHT)
        assert calls["plan"] == 0
        assert not result.planned

    def test_a_provisional_ladder_does_not_empty_the_queue(
        self, db, config, calls, monkeypatch
    ):
        monkeypatch.setattr(refresh, "resolve_ladder",
                            lambda c: Ladder([], provisional=True))
        refresh.run(db, config, now=NIGHT)
        assert calls["plan"] == 0

    def test_a_failed_scan_is_not_retried_all_night(self, db, config, monkeypatch):
        def boom(db, config):
            raise OSError("share went away")

        monkeypatch.setattr(index, "scan", boom)
        result = refresh.run(db, config, now=NIGHT)
        assert "share went away" in result.lines[-1]
        assert not refresh.due(db, config, NIGHT)

    def test_refuses_when_review_copies_would_be_scanned(self, db, config, calls,
                                                          tmp_path):
        config.safety.review_dir = tmp_path / "media" / "tv" / "vidsmasharr-test"
        result = refresh.run(db, config, now=NIGHT)
        assert calls["scan"] == 0
        assert "inside a library" in result.lines[-1]


class TestWorkerYields:
    def test_the_run_ends_between_jobs_when_asked(self, db, config, monkeypatch):
        monkeypatch.setattr(schedule, "tautulli_streams", lambda c: 0)
        stats = worker.run(db, config, ignore_schedule=True, yield_when=lambda: True,
                           progress=None)
        assert stats.attempted == 0
        assert "nightly library refresh" in stats.stopped_because
