"""Delta-indexing configuration, evaluation and alerting tests."""
from datetime import datetime, timedelta, timezone

from checker import service
from checker.config import Config
from checker.csv_loader import Site, merge_site_configs, parse_sites
from checker.evaluator import evaluate_delta
from checker.status_client import status_url

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
HEADER = "site_key,region,cron,max_duration_minutes,version,app"


def _entry(status, minutes_ago, code=200, upload="u1", at=NOW):
    ts = int((at - timedelta(minutes=minutes_ago)).timestamp() * 1000)
    return {"status": status, "code": code, "timeStamp": ts, "uploadId": upload, "message": f"{status} msg"}


def test_delta_column_is_optional_and_parses_yes_no():
    sites, errors = parse_sites(f"{HEADER}\na,us,0 * * * *,60,v1,shopify\n", {"us": "h"})
    assert not errors and sites[0].delta is False

    data = (f"{HEADER},delta,delta_cron,delta_max_duration_minutes\n"
            "a,us,0 * * * *,60,v1,shopify,Yes,*/15 * * * *,30\n"
            "b,us,0 * * * *,60,v1,shopify,,,\n"
            "c,us,0 * * * *,60,v1,shopify,maybe,,\n"
            "d,us,0 * * * *,60,v1,shopify,yes,,\n"
            "e,us,0 * * * *,60,v1,shopify,yes,bad,\n"
            "f,us,0 * * * *,60,v1,shopify,yes,*/15 * * * *,\n")
    sites, errors = parse_sites(data, {"us": "h"})
    assert [(s.site_key, s.delta, s.delta_cron, s.delta_max_duration_minutes) for s in sites] == [
        ("a", True, "*/15 * * * *", 30), ("b", False, "", 120), ("f", True, "*/15 * * * *", 120)]
    assert errors == ["line 4: delta must be yes or no",
                      "line 5: delta_cron is required when delta is yes",
                      "line 6: invalid delta_cron bad"]


def test_dashboard_site_config_delta_boolean_is_merged():
    records = [{"site_key": "a", "region": "us", "cron": "0 * * * *", "max_duration_minutes": 60,
                "version": "v1", "app": "shopify", "delta": True, "delta_cron": "*/15 * * * *",
                "delta_max_duration_minutes": 45, "is_enabled": True},
               {"site_key": "b", "region": "us", "cron": "0 * * * *", "max_duration_minutes": 60,
                "version": "v1", "app": "shopify", "delta": False, "delta_cron": None,
                "delta_max_duration_minutes": 120, "is_enabled": True}]
    sites, errors = merge_site_configs([], records, {"us": "h"})
    assert not errors
    assert (sites[0].delta, sites[0].delta_cron, sites[0].delta_max_duration_minutes) == (True, "*/15 * * * *", 45)
    assert sites[1].delta is False


def test_delta_status_url_uses_delta_endpoint():
    assert (status_url("feed-g-anz.unbxd.io", "site-1", "delta")
            == "https://feed-g-anz.unbxd.io/api/site-1/catalog/delta/status")
    assert status_url("feed.unbxd.io", "site-1") == "https://feed.unbxd.io/api/site-1/catalog/status"


DELTA_SITE = Site("a", "us", "0 * * * *", 60, delta=True, delta_cron="*/15 * * * *",
                  delta_max_duration_minutes=30)


def test_evaluate_delta_against_delta_cron():
    # NOW is 06:00; allowed time is 30 + 15 = 45 minutes, so the newest delta
    # run that must have finished is the 05:15 run.
    result = evaluate_delta(DELTA_SITE, [_entry("INDEXED", 30)], NOW)
    assert result["state"] == "ok" and result["scheduled_time"] == NOW - timedelta(minutes=45)
    missing = evaluate_delta(DELTA_SITE, [_entry("INDEXED", 50)], NOW)
    assert missing["state"] == "missing"
    assert evaluate_delta(DELTA_SITE, [], NOW)["state"] == "missing"
    assert evaluate_delta(DELTA_SITE, [_entry("INDEXED", 50), _entry("FAILED", 5, code=400)], NOW)["state"] == "failed"
    assert evaluate_delta(DELTA_SITE, [_entry("INDEXING", 10)], NOW)["state"] == "pending"
    stuck = evaluate_delta(DELTA_SITE, [_entry("INDEXING", 60)], NOW)
    assert stuck["state"] == "stuck" and stuck["overdue_minutes"] == 15


class FakeStore:
    def __init__(self):
        self.delta = {}
        self.deliveries = {}

    def get_delta_run(self, region, site_key):
        return self.delta.get((region, site_key))

    def upsert_delta_run(self, record):
        self.delta[(record["region"], record["site_key"])] = record

    def get_delivery(self, key):
        return self.deliveries.get(key)

    def insert_delivery(self, record):
        self.deliveries[record["dedupe_key"]] = record


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, subject, body, details=None):
        self.sent.append(subject)


def test_delta_failure_alerts_once_per_episode_then_recovers():
    cfg = Config(region_hosts={"us": "feed.unbxd.io"})
    site = DELTA_SITE
    store, notifier = FakeStore(), FakeNotifier()
    def run(entry_args, offset):
        at = NOW + timedelta(minutes=offset)
        status, minutes_ago, *rest = entry_args
        kwargs = rest[0] if rest else {}
        return service._check_delta(store, {"slack": notifier}, cfg, site,
                                    [_entry(status, minutes_ago, at=at, **kwargs)], at, [])

    assert run(("FAILED", 5, {"upload": "u1", "code": 400}), 0)["alerted"]
    # A second failed upload in the same episode must not alert again.
    assert not run(("FAILED", 1, {"upload": "u2", "code": 400}), 15)["alerted"]
    assert notifier.sent == ["Delta indexing alert: failed - a [us]"]
    row = store.delta[("us", "a")]
    assert row["state"] == "failed" and row["alert_sent"]
    assert row["status_url"] == "https://feed.unbxd.io/api/a/catalog/delta/status"

    assert run(("INDEXED", 1, {"upload": "u3"}), 30)["alerted"]
    assert notifier.sent[-1] == "Delta indexing alert: recovered - a [us]"
    assert store.delta[("us", "a")]["alert_episode_key"] is None

    # Healthy uploads afterwards are silent; a new failure starts a new episode.
    run(("INDEXED", 1, {"upload": "u4"}), 45)
    assert len(notifier.sent) == 2
    assert run(("FAILED", 1, {"upload": "u5", "code": 400}), 60)["alerted"]
    assert len(notifier.sent) == 3


def test_delta_recovery_retries_after_failed_delivery():
    cfg = Config(region_hosts={"us": "feed.unbxd.io"})
    site = DELTA_SITE
    store, notifier = FakeStore(), FakeNotifier()
    service._check_delta(store, {"slack": notifier}, cfg, site, [_entry("FAILED", 1, code=400)], NOW, [])

    class Broken:
        def send(self, *args, **kwargs):
            raise RuntimeError("down")

    outcome = service._check_delta(store, {"slack": Broken()}, cfg, site, [_entry("INDEXED", 1)], NOW, [])
    assert outcome["delivery_error"] and store.delta[("us", "a")]["alert_episode_key"]
    assert service._check_delta(store, {"slack": notifier}, cfg, site, [_entry("INDEXED", 1)], NOW, [])["alerted"]
    assert notifier.sent[-1].startswith("Delta indexing alert: recovered")


def test_delta_missing_alerts_once_while_uploads_stay_stale():
    cfg = Config(region_hosts={"us": "feed.unbxd.io"})
    store, notifier = FakeStore(), FakeNotifier()
    stale = [_entry("INDEXED", 60 * 24)]
    assert service._check_delta(store, {"slack": notifier}, cfg, DELTA_SITE, stale, NOW, [])["alerted"]
    later = NOW + timedelta(minutes=30)
    assert not service._check_delta(store, {"slack": notifier}, cfg, DELTA_SITE, stale, later, [])["alerted"]
    assert notifier.sent == ["Delta indexing alert: missing - a [us]"]
