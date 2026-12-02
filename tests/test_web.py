"""Web endpoint access-control and rendering tests."""
from checker.config import Config
from checker.csv_loader import Site


def test_health_endpoint_is_public(monkeypatch):
    """Health pings do not require dashboard credentials."""
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config())
    response = web.app.test_client().get("/healthz")
    assert response.status_code == 200
    assert response.json == {"status": "ok"}


def test_dashboard_redirects_to_dedicated_login(monkeypatch):
    """Unauthenticated dashboard requests go to the dedicated login page."""
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    web.app.secret_key = "test-key"
    response = web.app.test_client().get("/")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/login")


def test_login_creates_dashboard_session(monkeypatch):
    """Valid dashboard credentials establish a session without HTTP Basic Auth."""
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    client.get("/login")
    with client.session_transaction() as state:
        csrf_token = state["csrf_token"]
    response = client.post("/login", data={"username": "operator", "password": "secret", "csrf_token": csrf_token, "next": "/"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_dashboard_renders_mobile_table(monkeypatch):
    """Authenticated dashboard returns the responsive site table."""
    from checker import web

    class Store:
        def latest_runs(self):
            return [{"region": "sg", "site_key": "test-site", "version": "v2", "app": "shopify",
                     "state": "ok", "scheduled_time": "2026-11-19T09:00:00+00:00",
                     "checked_at": "2026-11-19T09:30:00+00:00", "latest_entry": {"status": "INDEXED", "code": 200},
                     "alert_sent": False, "status_url": "https://feed-apac.unbxd.io/api/test-site/catalog/status"}]
        def notification_groups(self):
            return []

    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    monkeypatch.setattr(web, "_store", Store)
    monkeypatch.setattr(web, "_configured_sites", lambda cfg, store=None: [Site("test-site", "sg", "0 */3 * * *", 120, "v2", "shopify")])
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/")
    assert response.status_code == 200
    assert b"test-site" in response.data
    assert b"Full feed" in response.data and b"Delta feed" in response.data
    assert b'data-refresh="60"' in response.data and b'http-equiv="refresh"' not in response.data
    assert b"icons/favicon-32.png" in response.data
    # Phone layout: collapsible rows with a ⋮ actions menu, and the ☰ nav menu.
    assert b'data-row-key="sg/test-site"' in response.data
    assert b'class="row-menu"' in response.data and b'class="row-toggle"' in response.data
    assert b'class="menu-toggle"' in response.data and b'id="site-menu"' in response.data
    from checker import __version__
    assert f"v{__version__}".encode() in response.data
    assert b"Every 3 hours at minute 00 UTC" in response.data
    assert b"viper.css" in response.data


def test_live_status_page_shows_localized_feed_timestamp_and_filter(monkeypatch):
    """Live page renders API status, status selector and open endpoint."""
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    monkeypatch.setattr(web, "_store", lambda: object())
    monkeypatch.setattr(web, "_live_sites", lambda cfg, store=None: [{
        "site_key": "test-site", "region": "us", "version": "v2", "app": "shopify",
        "state": "indexing", "api_status": "INDEXING", "code": 200,
        "timestamp_ms": 1795110000000, "status_url": "https://feed.unbxd.io/api/test-site/catalog/status", "error": "",
    }])
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/live-status")
    assert response.status_code == 200
    assert b"No failures reported across 1 site" in response.data
    assert b"INDEXING" in response.data
    assert b'data-filter="attention"' in response.data
    assert b"https://feed.unbxd.io/api/test-site/catalog/status" in response.data


def test_site_history_page_handles_site_before_first_check(monkeypatch):
    """A configured site with no stored runs gets an informative page, not 404."""
    from checker import web

    class Store:
        def site_history(self, site_key, region=""):
            return []

    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    monkeypatch.setattr(web, "_store", Store)
    monkeypatch.setattr(web, "_configured_sites", lambda cfg, store=None: [Site("test-site", "us", "0 */3 * * *", 120, "v2", "shopify")])
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/site/test-site?region=us")
    assert response.status_code == 200
    assert b"No check recorded yet" in response.data
    assert b"Every 3 hours at minute 00 UTC" in response.data
    assert b"https://feed.unbxd.io/api/test-site/catalog/status" in response.data


def test_dashboard_check_now_runs_checker(monkeypatch):
    """A signed-in Check now click runs one checker cycle and returns to the overview."""
    from checker import web

    calls = []
    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    monkeypatch.setattr(web, "run_checks", lambda cfg, **kwargs: calls.append((cfg, kwargs)) or {"counts": {}})
    monkeypatch.setattr(web, "_store", lambda: type("Store", (), {"latest_runs": lambda self: []})())
    monkeypatch.setattr(web, "_configured_sites", lambda cfg, store=None: [])
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    class ImmediateThread:
        def __init__(self, target=None, name=None, daemon=None):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(web.threading, "Thread", ImmediateThread)
    response = client.post("/run-checks", data={"csrf_token": "csrf"}, follow_redirects=True)
    assert response.status_code == 200
    assert len(calls) == 1
    assert b"Check started" in response.data
    assert b"Check now" in response.data


def test_run_endpoint_rejects_bad_token(monkeypatch):
    """The external scheduler endpoint rejects an invalid bearer token."""
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config(run_trigger_token="expected"))
    response = web.app.test_client().post("/internal/run-checks", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 401


def test_dashboard_shows_delta_status_for_delta_sites(monkeypatch):
    """Delta-enabled sites show their stored delta state; other sites show Off."""
    from checker import web

    class Store:
        def latest_runs(self):
            return []
        def notification_groups(self):
            return []
        def delta_runs(self):
            return [{"region": "anz-gcp", "site_key": "delta-site", "state": "failed",
                     "checked_at": "2026-12-01T05:00:00+00:00", "alert_sent": True,
                     "latest_entry": {"status": "FAILED", "code": 400, "timeStamp": 1795996945000},
                     "status_url": "https://feed-g-anz.unbxd.io/api/delta-site/catalog/delta/status"}]

    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key"))
    monkeypatch.setattr(web, "_store", Store)
    monkeypatch.setattr(web, "_configured_sites", lambda cfg, store=None: [
        Site("delta-site", "anz-gcp", "0 * * * *", 60, "v1", "shopify", True),
        Site("full-only", "us", "0 * * * *", 60, "v1", "shopify")])
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/")
    assert response.status_code == 200
    assert b"/api/delta-site/catalog/delta/status" in response.data
    assert b"status s-bad" in response.data
    assert b'data-group="attention"' in response.data  # delta failure alone needs attention
    assert b'name="delta"' in response.data


def test_settings_page_shows_recipient_groups_and_channels(monkeypatch):
    from checker import web

    class Store:
        def notification_groups(self):
            return [{"group_key": "commerce", "email_recipients": ["ops@example.com"],
                     "slack_recipients": ["U1"], "slack_channels": ["C0123ABCD"]}]

    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret",
                                                           flask_secret_key="test-key", alert_channel="slack"))
    monkeypatch.setattr(web, "_store", Store)
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/settings")
    assert response.status_code == 200
    assert b'name="commerce_slack_channels"' in response.data and b"C0123ABCD" in response.data
    assert b'name="enrichment_emails"' in response.data


def test_favicon_is_served_publicly(monkeypatch):
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config())
    response = web.app.test_client().get("/favicon.ico")
    assert response.status_code == 200 and response.mimetype == "image/png"
    response.close()


def test_overview_headline_states_the_finding():
    from checker import web
    counts = {"attention": 2, "pending": 1, "ok": 3, "no_data": 0}
    assert web._overview_headline(counts, 6) == "2 of 6 sites need attention"
    assert web._overview_headline({**counts, "attention": 1}, 6) == "1 of 6 sites needs attention"
    assert web._overview_headline({"attention": 0, "pending": 0, "ok": 4, "no_data": 0}, 4) == "All 4 sites are healthy"
    assert web._overview_headline({"attention": 0, "pending": 0, "ok": 0, "no_data": 0}, 0) == "No sites are being monitored yet"


def test_recent_runs_are_oldest_first_and_capped():
    from checker import web
    history = [{"region": "us", "site_key": "a", "scheduled_time": f"2026-12-01T{h:02d}:00:00+00:00",
                "checked_at": f"2026-12-01T{h:02d}:30:00+00:00", "state": "ok" if h % 5 else "failed"}
               for h in range(20)]
    runs = web._recent_runs(history)[("us", "a")]
    assert len(runs) == web.RECENT_RUNS_LENGTH
    assert runs[0]["scheduled_time"] < runs[-1]["scheduled_time"]
    assert runs[-1]["scheduled_time"].startswith("2026-12-01T19")


def test_docs_page_lists_commands_and_live_config(monkeypatch):
    from checker import web
    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret",
                                                           flask_secret_key="test-key", buffer_minutes=20))
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/docs")
    assert response.status_code == 200
    assert b"/viper-check status zamels delta" in response.data
    assert b"feed-g-anz.unbxd.io" in response.data      # region table comes from config
    assert b"Now 20." in response.data                  # live BUFFER_MINUTES
    assert b'href="/docs" class="active"' in response.data


def test_changelog_page_lists_current_release_with_docs_links(monkeypatch):
    from checker import __version__, web
    from checker.changelog import CHANGELOG
    monkeypatch.setattr(web, "load_config", lambda: Config(dashboard_user="operator", dashboard_password="secret",
                                                           flask_secret_key="test-key"))
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    response = client.get("/changelog")
    assert response.status_code == 200
    assert CHANGELOG[0]["version"] == __version__          # newest entry matches the shown version
    assert b"Version 1.1.0" in response.data and b"Current" in response.data
    assert b"Slack command" in response.data and b'href="/docs#slack"' in response.data
    assert b'href="/changelog"' in response.data           # version label links here


def _signed_in_client(monkeypatch, cfg, groups):
    from checker import web

    class Store:
        def notification_groups(self):
            return groups

    monkeypatch.setattr(web, "load_config", lambda: cfg)
    monkeypatch.setattr(web, "_store", Store)
    web.app.secret_key = "test-key"
    client = web.app.test_client()
    with client.session_transaction() as state:
        state["viper_authenticated"] = True
        state["csrf_token"] = "csrf"
    return web, client


TEST_CFG = dict(dashboard_user="operator", dashboard_password="secret", flask_secret_key="test-key",
                slack_bot_token="xoxb", emailjs_service_id="s", emailjs_template_id="t", emailjs_public_key="k",
                emailjs_to_email="env@example.com", emailjs_cc_emails=["cc@example.com"])


def test_test_delivery_page_lists_saved_recipients(monkeypatch):
    groups = [{"group_key": "commerce", "slack_recipients": ["U0AE968E7H6"], "slack_channels": ["C0123ABCD"],
               "email_recipients": ["ops@example.com"]}]
    _, client = _signed_in_client(monkeypatch, Config(**TEST_CFG), groups)
    response = client.get("/test-delivery")
    assert response.status_code == 200
    for value in (b"U0AE968E7H6", b"C0123ABCD", b"ops@example.com", b"Send to all 3",
                  b"No recipients saved for Enrichment"):
        assert value in response.data


def test_test_delivery_sends_to_each_recipient_and_reports_failures(monkeypatch):
    groups = [{"group_key": "commerce", "slack_recipients": ["U1"], "slack_channels": ["C1"],
               "email_recipients": ["ops@example.com"]}]
    web, client = _signed_in_client(monkeypatch, Config(**TEST_CFG), groups)
    slack_calls, email_calls = [], []

    class Slack:
        def __init__(self, token, users, channels):
            self.users, self.channels = users, channels
        def send(self, subject, body, details=None):
            slack_calls.append((self.users, self.channels))
            if self.channels:
                raise RuntimeError("Slack delivery failed: channel C1: not_in_channel (invite the Viper bot to this channel)")

    class Email:
        def __init__(self, cfg):
            email_calls.append((cfg.emailjs_to_email, cfg.emailjs_cc_emails))
        def send(self, subject, body, details=None):
            assert subject == "Viper Keeper test alert"

    monkeypatch.setattr(web, "SlackWebAPINotifier", Slack)
    monkeypatch.setattr(web, "EmailJSNotifier", Email)
    response = client.post("/test-delivery", data={"csrf_token": "csrf", "group": "commerce"})
    assert response.status_code == 200
    assert slack_calls == [(["U1"], []), ([], ["C1"])]
    assert email_calls == [("ops@example.com", [])]   # only the tested address; env CC left out
    assert response.data.count(b"status s-ok\">Sent") == 2
    assert b"not_in_channel (invite the Viper bot to this channel)" in response.data


def test_test_delivery_checks_typed_ids_and_csrf(monkeypatch):
    web, client = _signed_in_client(monkeypatch, Config(**{**TEST_CFG, "slack_bot_token": ""}), [])
    bad = client.post("/test-delivery", data={"csrf_token": "csrf", "kind": "slack_user", "target": "@allen"})
    assert b"Not a valid slack user ID" in bad.data
    no_token = client.post("/test-delivery", data={"csrf_token": "csrf", "kind": "slack_user", "target": "U1"})
    assert b"SLACK_BOT_TOKEN is not set" in no_token.data
    assert client.post("/test-delivery", data={"csrf_token": "wrong", "kind": "email", "target": "a@b.co"}).status_code == 400
