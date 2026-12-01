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
