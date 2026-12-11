"""Slack channel delivery and /viper-check status command tests."""
import hashlib
import hmac
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from checker import service, web
from checker.config import Config
from checker.csv_loader import Site
from checker.notifiers import SlackWebAPINotifier

SITES = [
    Site("ss-unbxd-ganz-Zamelsprod18071751637447", "anz-gcp", "*/30 * * * *", 60, "v1", "shopify",
         True, "*/15 * * * *", 30),
    Site("ss-unbxd-aanz-bsr-stancash-prod35741749718105", "au", "0 * * * *", 120, "v2", "shopify"),
    Site("ss-unbxd-aanz-Bsr-Billy-Guyatts-prod35741769069504", "au", "44 */3 * * *", 120, "v2", "shopify"),
]


def test_slack_notifier_posts_to_channels_and_users(monkeypatch):
    calls = []

    class Response:
        ok = True
        def __init__(self, payload):
            self.payload = payload
        def json(self):
            if "users" in self.payload:
                return {"ok": True, "channel": {"id": "D1"}}
            return {"ok": True}

    def fake_post(url, headers, json, timeout):
        calls.append((url.rsplit("/", 1)[-1], json))
        return Response(json)

    monkeypatch.setattr("checker.notifiers.requests.post", fake_post)
    SlackWebAPINotifier("xoxb", ["U1"], ["C1"]).send("Subject", "Body")
    assert ("chat.postMessage", {"channel": "C1", "text": "*Subject*\nBody"}) in calls
    assert ("chat.postMessage", {"channel": "D1", "text": "*Subject*\nBody"}) in calls
    calls.clear()
    SlackWebAPINotifier("xoxb", [], ["C2"]).send("S", "B")
    assert calls == [("chat.postMessage", {"channel": "C2", "text": "*S*\nB"})]


def test_group_notifier_uses_group_channels_then_env_fallback():
    cfg = Config(alert_channel="slack", slack_bot_token="xoxb", slack_channel_ids=["CENV"])
    grouped = service._group_notifiers(cfg, {"commerce": {"slack_channels": ["CGROUP"]}}, "shopify")
    assert grouped["slack"].channel_ids == ["CGROUP"]
    fallback = service._group_notifiers(cfg, {}, "enrichment")
    assert fallback["slack"].channel_ids == ["CENV"] and fallback["slack"].recipient_ids == []


def test_parse_status_command_defaults_to_full():
    assert web._parse_status_command("status zamels") == ("zamels", "full")
    assert web._parse_status_command("status Zamels DELTA") == ("Zamels", "delta")
    assert web._parse_status_command("status zamels full") == ("zamels", "full")
    assert isinstance(web._parse_status_command("status"), str)
    assert isinstance(web._parse_status_command("status a b"), str)


def test_status_lookup_matches_partial_site_key(monkeypatch):
    requested = []

    def fake_fetch(self, host, site_key, feed="full"):
        requested.append((host, site_key, feed))
        return [{"status": "INDEXED", "code": 200, "timeStamp": 1796095937000, "productCount": 10,
                 "message": "success"}]

    monkeypatch.setattr(web.StatusClient, "fetch", fake_fetch)
    text = web._status_command_text(Config(), SITES, "zamels", "delta")
    assert requested == [("feed-g-anz.unbxd.io", "ss-unbxd-ganz-Zamelsprod18071751637447", "delta")]
    assert "*INDEXED* · 200" in text and "catalog/delta/status" in text and "Products: 10" in text

    requested.clear()
    text = web._status_command_text(Config(), SITES, "bsr", "full")
    assert len(requested) == 2 and text.count("Status: *INDEXED*") == 2
    assert "No configured site key" in web._status_command_text(Config(), SITES, "nope", "full")


def test_status_lookup_asks_to_narrow_many_matches(monkeypatch):
    many = [Site(f"site-{i}", "us", "0 * * * *", 60) for i in range(web.STATUS_MATCH_LIMIT + 1)]
    monkeypatch.setattr(web.StatusClient, "fetch", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    text = web._status_command_text(Config(), many, "site", "full")
    assert "Be more specific" in text


def test_slash_status_command_replies_immediately_and_posts_result(monkeypatch):
    cfg = Config(slack_signing_secret="secret")
    monkeypatch.setattr(web, "load_config", lambda: cfg)
    started = []

    class Thread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            started.append((target, args))
        def start(self):
            pass

    monkeypatch.setattr(web.threading, "Thread", Thread)
    body = urlencode({"command": "/viper-check", "user_id": "UANYONE", "text": "status zamels",
                      "response_url": "https://hooks.slack.com/commands/T/1/abc"})
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(b"secret", f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    response = web.app.test_client().post("/slack/commands", data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})
    assert response.status_code == 200
    assert "full status for `zamels`" in response.json["text"]
    assert response.json["response_type"] == "in_channel"
    assert started[0][0] is web._answer_status_command
    assert started[0][1][1:3] == ("zamels", "full")


def test_slack_command_result_is_posted_to_the_conversation(monkeypatch):
    posted = []

    class Response:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(web.requests, "post", lambda url, json, timeout: posted.append(json) or Response())
    web._send_slack_command_result("https://hooks.slack.com/commands/T/1/abc", "done")
    assert posted == [{"response_type": "in_channel", "replace_original": False, "text": "done"}]


def test_slash_command_rejects_bad_signature(monkeypatch):
    monkeypatch.setattr(web, "load_config", lambda: Config(slack_signing_secret="secret"))
    response = web.app.test_client().post("/slack/commands", data={"command": "/viper-check", "text": "status x"},
                                          headers={"X-Slack-Request-Timestamp": str(int(time.time())),
                                                   "X-Slack-Signature": "v0=bad"})
    assert response.status_code == 401


def _signed_post(client, path, body, secret="secret", content_type="application/json"):
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    return client.post(path, data=body, headers={"Content-Type": content_type,
                                                 "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})


def test_slack_events_answers_url_verification(monkeypatch):
    monkeypatch.setattr(web, "load_config", lambda: Config(slack_signing_secret="secret"))
    client = web.app.test_client()
    response = _signed_post(client, "/slack/events", '{"type": "url_verification", "challenge": "abc123"}')
    assert response.status_code == 200 and response.json == {"challenge": "abc123"}
    bad = client.post("/slack/events", data='{"type": "url_verification", "challenge": "x"}',
                      headers={"Content-Type": "application/json", "X-Slack-Request-Timestamp": str(int(time.time())),
                               "X-Slack-Signature": "v0=bad"})
    assert bad.status_code == 401


def test_app_home_opened_publishes_in_background(monkeypatch):
    monkeypatch.setattr(web, "load_config", lambda: Config(slack_signing_secret="secret"))
    started = []

    class Thread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            started.append((target, args))
        def start(self):
            pass

    monkeypatch.setattr(web.threading, "Thread", Thread)
    client = web.app.test_client()
    body = '{"type": "event_callback", "event": {"type": "app_home_opened", "tab": "home", "user": "U42"}}'
    assert _signed_post(client, "/slack/events", body).status_code == 200
    assert len(started) == 1 and started[0][0] is web._publish_app_home and started[0][1][1] == "U42"
    started.clear()
    messages_tab = '{"type": "event_callback", "event": {"type": "app_home_opened", "tab": "messages", "user": "U42"}}'
    _signed_post(client, "/slack/events", messages_tab)
    assert started == []  # only the Home tab gets a view


def _overview(rows):
    return {"rows": rows, "headline": "1 site is failing right now", "refreshed_at": "2026-12-02T04:45:00+00:00"}


def _live_row(site_key, state, api_status, code=200, delta=None, error="", group="success"):
    return {"site_key": site_key, "region": "anz-gcp", "app": "shopify", "version": "v1", "state": state,
            "group": group, "api_status": api_status, "code": code, "timestamp_ms": 1796095937000,
            "error": error, "detail": "", "cron": "*/30 * * * *", "cron_description": "Every 30 minutes",
            "status_url": f"https://feed-g-anz.unbxd.io/api/{site_key}/catalog/status",
            "delta": delta, "delta_cron": "*/15 * * * *" if delta else "",
            "delta_cron_description": "Every 15 minutes" if delta else ""}


def _sections(view):
    return [b for b in view["blocks"] if b["type"] == "section"]


def test_app_home_view_is_a_grid_of_site_cards_grouped_by_status():
    delta = {"state": "failure", "api_status": "FAILED", "code": 400, "timestamp_ms": 1795999562000,
             "error": "", "detail": "", "status_url": "https://feed-g-anz.unbxd.io/api/zamels/catalog/delta/status"}
    rows = [_live_row("ss-unbxd-ganz-Zamels123", "success", "INDEXED", delta=delta, group="attention"),
            _live_row("ss-unbxd-aanz-stancash456", "success", "INDEXED", group="success"),
            _live_row("ss-unbxd-sg-andamen789", "no_status", "", code=None, error="timeout", group="no_status")]
    view = web._app_home_view(_overview(rows), "https://viper.example.com")
    sections = _sections(view)
    assert sections[0]["text"]["text"] == ":red_circle:  *Failing*  ·  1"
    failing_card = sections[1]["fields"][0]["text"].split("\n")
    # Name drops the shared prefix but still links to the full site key's status API.
    assert failing_card[0] == "*<https://feed-g-anz.unbxd.io/api/ss-unbxd-ganz-Zamels123/catalog/status|ganz-Zamels123>*"
    assert failing_card[1] == "anz-gcp · :large_green_circle: INDEXED 200 · 1 Dec · every 30m"
    assert failing_card[2] == ("<https://feed-g-anz.unbxd.io/api/zamels/catalog/delta/status|Δ> "
                               ":red_circle: FAILED 400 · 30 Nov · every 15m")
    # In the Succeeded group the status is implied by the heading, and no delta line without delta.
    succeeded_card = next(s["fields"][0]["text"] for s in sections
                          if "fields" in s and "stancash456" in s["fields"][0]["text"])
    assert succeeded_card.split("\n")[1] == "anz-gcp · 1 Dec · every 30m"
    assert "Delta" not in succeeded_card and "INDEXED" not in succeeded_card
    no_status_card = next(s["fields"][0]["text"] for s in sections if "fields" in s and "andamen" in s["fields"][0]["text"])
    assert ":warning: API unavailable" in no_status_card


def test_live_feed_keeps_newest_api_entry_and_adds_schedule_warning():
    site = Site("ss-unbxd-aapac-prod-bigPharmacy69661758605295", "sg", "0 * * * *", 120, "v1", "shopify")
    indexed_at = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    history = [{"status": "INDEXED", "code": 200, "timeStamp": int(indexed_at.timestamp() * 1000)}]
    cfg = Config(buffer_minutes=15, region_hosts={"sg": "feed-g-apac.unbxd.io"})
    now = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    row = web._live_feed_row(site, history, cfg, "https://example/status", "full", now=now)
    assert row["state"] == "success"
    assert row["api_status"] == "INDEXED"
    assert row["timestamp_ms"] == history[0]["timeStamp"]
    assert row["schedule"]["state"] == "missing"
    assert row["schedule"]["label"] == "No run for current schedule (4d ago)"


def test_schedule_warning_same_day_does_not_repeat_api_time():
    label = web._schedule_indicator_label(
        "pending", int(datetime(2026, 12, 11, 15, 30, tzinfo=timezone.utc).timestamp() * 1000),
        datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc), feed="full")
    assert label == "Waiting for latest cron run"


def test_live_feed_has_no_schedule_warning_for_current_slot():
    site = Site("ss-unbxd-aapac-prod-bigPharmacy69661758605295", "sg", "0 * * * *", 120, "v1", "shopify")
    scheduled = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    history = [{"status": "INDEXED", "code": 200, "timeStamp": int(scheduled.replace(minute=10).timestamp() * 1000)}]
    cfg = Config(buffer_minutes=15, region_hosts={"sg": "feed-g-apac.unbxd.io"})
    row = web._live_feed_row(site, history, cfg, "https://example/status", "full", now=scheduled.replace(minute=20))
    assert row["state"] == "success"
    assert "schedule" not in row


def test_short_cron_and_feed_time():
    assert web._short_cron("*/30 * * * *") == "every 30m"
    assert web._short_cron("0 * * * *") == "hourly"
    assert web._short_cron("44 */3 * * *") == "every 3h"
    assert web._short_cron("55 2 * * *") == "daily 02:55"
    assert web._short_cron("0 9 * * 1") == "`0 9 * * 1`"
    now = web.datetime(2026, 12, 1, 6, 0, tzinfo=web.timezone.utc)
    assert web._feed_when({"timestamp_ms": 1796095937000}, "*/30 * * * *", now) == ["9:02 AM", "every 30m"]


def test_app_home_view_fits_many_sites_within_slack_limits():
    rows = [_live_row(f"ss-unbxd-site-number-{i:03d}-prod", "success", "INDEXED") for i in range(300)]
    view = web._app_home_view(_overview(rows), "")
    assert len(view["blocks"]) <= 100
    assert all(len(section.get("fields", [])) <= 10 for section in _sections(view))
    assert sum(len(section.get("fields", [])) for section in _sections(view)) == 300


def test_app_home_publishes_loading_then_live_view_and_reuses_it_for_a_minute(monkeypatch):
    published, fetches = [], []
    monkeypatch.setattr(web, "_store", lambda: None)
    monkeypatch.setattr(web, "_live_sites", lambda cfg, store=None: fetches.append(1) or [_live_row("zamels", "success", "INDEXED")])
    monkeypatch.setattr(web, "_views_publish", lambda cfg, user, view: published.append(view["blocks"][0]["text"]["text"]))
    monkeypatch.setitem(web._app_home_cache, "overview", None)
    cfg = Config(slack_bot_token="xoxb")
    web._publish_app_home(cfg, "U1")
    assert published == ["Checking live status…", "No failures reported across 1 site"]
    published.clear()
    web._publish_app_home(cfg, "U2")           # within 60s: no loading view, no new API calls
    assert published == ["No failures reported across 1 site"] and len(fetches) == 1
