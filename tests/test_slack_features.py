"""Slack channel delivery and /viper-check status command tests."""
import hashlib
import hmac
import time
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


def test_app_home_view_is_one_line_per_site_grouped_by_status():
    delta = {"state": "failure", "api_status": "FAILED", "code": 400, "timestamp_ms": 1795999562000,
             "error": "", "detail": "", "status_url": "https://feed-g-anz.unbxd.io/api/zamels/catalog/delta/status"}
    rows = [_live_row("zamels", "success", "INDEXED", delta=delta, group="attention"),
            _live_row("stancash", "no_status", "", code=None, error="timeout", group="no_status")]
    view = web._app_home_view(_overview(rows), "https://viper.example.com")
    sections = [b["text"]["text"] for b in view["blocks"] if b["type"] == "section"]
    assert view["blocks"][0]["text"]["text"] == "1 site is failing right now"
    # Each group is one section: a heading line, then one line per site.
    failing = next(text for text in sections if "Failing" in text).split("\n")
    assert failing[0] == ":red_circle:  *Failing  ·  1*"
    assert failing[1] == ("*<https://feed-g-anz.unbxd.io/api/zamels/catalog/status|zamels>*  ·  anz-gcp  —  "
                          "Full :large_green_circle: INDEXED 200 (1 Dec, every 30m)  ·  "
                          "<https://feed-g-anz.unbxd.io/api/zamels/catalog/delta/status|Delta> "
                          ":red_circle: FAILED 400 (30 Nov, every 15m)")
    no_status = next(text for text in sections if "No status" in text).split("\n")
    assert no_status[1].endswith("Full :warning: unavailable (1 Dec, every 30m)")
    assert "Delta" not in no_status[1]                     # no delta mention for sites without it
    assert "|Full API>" not in str(view) and "/site/" not in str(view)


def test_short_cron_and_same_day_time():
    assert web._short_cron("*/30 * * * *") == "every 30m"
    assert web._short_cron("0 * * * *") == "hourly"
    assert web._short_cron("44 */3 * * *") == "every 3h"
    assert web._short_cron("55 2 * * *") == "daily 02:55"
    assert web._short_cron("0 9 * * 1") == "`0 9 * * 1`"
    now = web.datetime(2026, 12, 1, 6, 0, tzinfo=web.timezone.utc)
    snap = {"state": "success", "api_status": "INDEXED", "code": 200, "timestamp_ms": 1796095937000}
    assert web._live_text(snap, "*/30 * * * *", now) == ":large_green_circle: INDEXED 200 (9:02 AM, every 30m)"


def test_app_home_view_fits_many_sites_within_slack_limits():
    rows = [_live_row(f"ss-unbxd-site-number-{i:03d}-prod", "success", "INDEXED") for i in range(300)]
    view = web._app_home_view(_overview(rows), "")
    assert len(view["blocks"]) <= 100
    assert all(len(b["text"]["text"]) <= 3000 for b in view["blocks"] if b["type"] == "section")
    assert sum(b["text"]["text"].count("|ss-unbxd-site-number") for b in view["blocks"] if b["type"] == "section") == 300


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
