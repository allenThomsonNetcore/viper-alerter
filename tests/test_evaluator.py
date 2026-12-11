"""Evaluator behavior tests."""
from datetime import datetime, timedelta, timezone

import pytest

from checker.csv_loader import Site
from checker.evaluator import evaluate, open_schedule_windows

UTC = timezone.utc
T = datetime(2026, 10, 23, 6, 0, tzinfo=UTC)
SITE = Site("test", "apac", "0 */3 * * *", 120)


@pytest.fixture
def sample():
    """Realistic endpoint sample entry."""
    return [{"fileName": "n/a", "uploadId": "8b373a7b", "status": "INDEXED", "timeStamp": 1792736390000,
             "message": "success time-taken: [ 6 minutes 16 seconds ]", "code": 200,
             "productCount": 15249, "date": "2026-10-23 06:19:50", "uploadIp": "N/A"}]


def ev(history, now, boundary=None):
    """Evaluate a fixture against the current three-hour slot."""
    return evaluate(SITE, history, now, T, boundary or datetime(2026, 10, 23, 9, 0, tzinfo=UTC))


def test_ok(sample):
    """Success history yields ok."""
    assert ev(sample, datetime(2026, 10, 23, 7, 0, tzinfo=UTC))["state"] == "ok"


@pytest.mark.parametrize("minute", [30, 60, 90])
def test_pending_during_grace(minute):
    """No history remains pending before deadline."""
    assert ev([], T + timedelta(minutes=minute), datetime(2026, 10, 23, 9, 0, tzinfo=UTC))["state"] == "pending"


@pytest.mark.parametrize("status,expected", [("FAILED", "failed"), ("ABORTED", "failed"), ("REJECTED", "rejected"), ("INDEXING", "pending"), ("WAT", "unknown")])
def test_status_classes(status, expected):
    """Terminal and in-flight status values are classified."""
    hist = [{"status": status, "code": 500 if status == "FAILED" else 200, "timeStamp": int(T.timestamp() * 1000)}]
    assert ev(hist, T.replace(minute=30))["state"] == expected


def test_stuck_and_missing_after_deadline():
    """In progress becomes stuck and absent history becomes missing at deadline."""
    now = datetime(2026, 10, 23, 8, 16, tzinfo=UTC)
    hist = [{"status": "INDEXING", "code": 200, "timeStamp": int(T.timestamp() * 1000)}]
    assert ev(hist, now)["state"] == "stuck"
    assert ev([], now)["state"] == "missing"


def test_late_entry_excluded_at_next_boundary():
    """Late completion beyond next cron time is not attributed to old run."""
    entry = [{"status": "INDEXED", "code": 200, "timeStamp": int(datetime(2026, 10, 23, 9, 1, tzinfo=UTC).timestamp() * 1000)}]
    assert ev(entry, datetime(2026, 10, 23, 10, 0, tzinfo=UTC))["state"] == "missing"


def test_newest_failure_after_success_wins():
    """A newer failure in the same scheduled window is not masked by success."""
    success_at = datetime(2026, 10, 23, 6, 10, tzinfo=UTC)
    failure_at = datetime(2026, 10, 23, 6, 20, tzinfo=UTC)
    history = [
        {"status": "FAILED", "code": 500, "timeStamp": int(failure_at.timestamp() * 1000)},
        {"status": "INDEXED", "code": 200, "timeStamp": int(success_at.timestamp() * 1000)},
    ]
    result = evaluate(SITE, history, datetime(2026, 10, 23, 7, 0, tzinfo=UTC), T,
                      datetime(2026, 10, 23, 9, 0, tzinfo=UTC))
    assert result["state"] == "failed"


def test_previous_run_and_utc():
    """UTC-aware scheduled timestamps remain stable."""
    old = datetime(2026, 10, 23, 3, 0, tzinfo=UTC)
    assert evaluate(SITE, [], datetime(2026, 10, 23, 6, 0, tzinfo=UTC), old, T)["state"] == "missing"


def test_long_cron_windows_stay_previous_and_latest():
    """A cron longer than the allowance still scores the previous and latest runs."""
    now = datetime(2026, 10, 23, 8, 0, tzinfo=UTC)
    windows = open_schedule_windows(SITE, now, 15)
    assert [start for start, _ in windows] == [
        datetime(2026, 10, 23, 3, 0, tzinfo=UTC),
        datetime(2026, 10, 23, 6, 0, tzinfo=UTC),
    ]


def test_hourly_run_stays_open_until_the_allowance_ends():
    """An hourly run with no upload is still scored after newer hours have started."""
    site = Site("pharmacy", "sg", "0 * * * *", 120)
    scheduled = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)  # 7:30 pm IST
    during = datetime(2026, 12, 7, 15, 30, tzinfo=UTC)  # 9:00 pm IST, deadline is 9:45
    after = datetime(2026, 12, 7, 16, 30, tzinfo=UTC)  # 10:00 pm IST
    assert scheduled in [start for start, _ in open_schedule_windows(site, during, 15)]
    assert evaluate(site, [], during, scheduled, scheduled + timedelta(hours=1), 15)["state"] == "pending"
    assert scheduled in [start for start, _ in open_schedule_windows(site, after, 15)]
    assert datetime(2026, 12, 7, 13, 0, tzinfo=UTC) not in [start for start, _ in open_schedule_windows(site, after, 15)]
    assert evaluate(site, [], after, scheduled, scheduled + timedelta(hours=1), 15)["state"] == "missing"
