"""Pure schedule and history evaluation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from croniter import croniter

from checker.csv_loader import Site

UTC = timezone.utc
SUCCESS = {"INDEXED"}
FAILURE = {"FAILED", "ERROR", "ABORTED"}
REJECTED = {"REJECTED"}
IN_PROGRESS = {"INDEXING", "PROCESSING", "IN_PROGRESS", "ACCEPTED", "QUEUED"}


def classify_entry(entry: dict[str, Any]) -> str:
    """Classify one status API history entry."""
    status = str(entry.get("status", "UNKNOWN")).upper()
    code = entry.get("code")
    if status in REJECTED: return "rejected"
    if status in FAILURE: return "failed"
    if status in IN_PROGRESS: return "in_progress"
    if status not in SUCCESS and code is not None and code != 200: return "failed"
    if status in SUCCESS and code == 200: return "ok"
    return "unknown"


def schedule_times(site: Site, now: datetime) -> tuple[datetime, datetime, datetime]:
    """Return previous and latest schedule times and next schedule after latest."""
    now = now.astimezone(UTC)
    # croniter's get_prev is exclusive; shifting by a microsecond makes a run
    # scheduled exactly at `now` count as the latest due run.
    itr = croniter(site.cron, now + timedelta(microseconds=1))
    latest = itr.get_prev(datetime).replace(tzinfo=UTC)
    previous = croniter(site.cron, latest).get_prev(datetime).replace(tzinfo=UTC)
    following = croniter(site.cron, latest).get_next(datetime).replace(tzinfo=UTC)
    return previous, latest, following


def open_schedule_windows(site: Site, now: datetime, buffer_minutes: int = 15
                          ) -> list[tuple[datetime, datetime]]:
    """Return every scheduled run still inside its allowance, plus the newest one past it.

    Scoring only the previous and latest runs drops a short cron before
    max_duration plus buffer elapses, so a silent run stays pending and never
    alerts. The extra run past the deadline is what flips that run to missing.
    """
    now = now.astimezone(UTC)
    _, latest, following = schedule_times(site, now)
    allowance = timedelta(minutes=site.max_duration_minutes + buffer_minutes)
    slots = [latest]
    cursor = latest
    while len(slots) < 500:
        older = croniter(site.cron, cursor).get_prev(datetime).replace(tzinfo=UTC)
        slots.append(older)
        if older + allowance < now:
            break
        cursor = older
    slots.reverse()
    return [(scheduled, slots[index + 1] if index + 1 < len(slots) else following)
            for index, scheduled in enumerate(slots)]


def evaluate(site: Site, history: list[dict[str, Any]], now: datetime, scheduled_time: datetime,
             next_scheduled_time: datetime, buffer_minutes: int = 15,
             timestamp_semantics: str = "finish") -> dict[str, Any]:
    """Evaluate one scheduled run without performing I/O."""
    now = now.astimezone(UTC)
    deadline = scheduled_time + timedelta(minutes=site.max_duration_minutes + buffer_minutes)
    candidates = []
    for entry in history:
        try:
            ts = datetime.fromtimestamp(float(entry["timeStamp"]) / 1000, UTC)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if timestamp_semantics == "finish":
            belongs = scheduled_time <= ts < next_scheduled_time
        else:
            belongs = scheduled_time <= ts < min(next_scheduled_time, deadline)
        if belongs:
            candidates.append((ts, entry))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    classify = classify_entry
    classes = [(classify(entry), entry) for _, entry in candidates]
    # History is sorted newest-first. The newest known entry is the current
    # state for this scheduled run; an older success must not mask a later fail.
    if classes and classes[0][0] != "in_progress":
        state, latest = classes[0]
    elif classes and all(c == "in_progress" for c, _ in classes):
        state, latest = ("stuck" if now >= deadline else "pending"), classes[0][1]
    elif classes and classes[0][0] == "in_progress":
        state, latest = ("stuck" if now >= deadline else "pending"), classes[0][1]
    elif not classes:
        state, latest = ("missing" if now >= deadline else "pending"), None
    else:
        state, latest = "unknown", classes[0][1]
    return {"state": state, "scheduled_time": scheduled_time, "deadline": deadline,
            "overdue_minutes": max(0, int((now - deadline).total_seconds() // 60)),
            "latest_entry": latest, "entries": [e for _, e in candidates]}


def evaluate_delta(site: Site, history: list[dict[str, Any]], now: datetime,
                   buffer_minutes: int = 15) -> dict[str, Any]:
    """Evaluate delta indexing against the site's delta cron.

    The newest delta entry decides failed/rejected/stuck. A successful entry must
    have finished after the most recent delta run whose allowed time
    (delta_max_duration_minutes + buffer) has fully elapsed; otherwise the delta
    run is missing.
    """
    now = now.astimezone(UTC)
    allowed = timedelta(minutes=site.delta_max_duration_minutes + buffer_minutes)
    expected = croniter(site.delta_cron, now - allowed + timedelta(microseconds=1)).get_prev(datetime)
    expected = expected.replace(tzinfo=UTC)
    deadline = expected + allowed
    timed = []
    for entry in history:
        try:
            timed.append((datetime.fromtimestamp(float(entry["timeStamp"]) / 1000, UTC), entry))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    entry_time, latest = max(timed, key=lambda pair: pair[0]) if timed else (None, None)
    overdue = 0
    if latest is None:
        state = "missing"
    else:
        state = classify_entry(latest)
        if state == "in_progress":
            state = "stuck" if now >= entry_time + allowed else "pending"
            overdue = max(0, int((now - entry_time - allowed).total_seconds() // 60))
        elif state == "ok" and entry_time < expected:
            state = "missing"
    if state == "missing":
        # Measure from the first delta run missed after the newest upload, so a
        # long outage reports its full length rather than one cron interval.
        missed_deadline = deadline
        if entry_time is not None:
            first_missed = croniter(site.delta_cron, entry_time).get_next(datetime).replace(tzinfo=UTC)
            missed_deadline = min(deadline, first_missed + allowed)
        overdue = max(0, int((now - missed_deadline).total_seconds() // 60))
    return {"state": state, "latest_entry": latest, "entry_time": entry_time,
            "scheduled_time": expected, "deadline": deadline, "overdue_minutes": overdue}
