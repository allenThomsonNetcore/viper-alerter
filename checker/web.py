"""Flask dashboard and protected cron trigger for the indexing checker."""
from __future__ import annotations

import hmac
import os
import io
import logging
import secrets
import csv
import re
import time
import requests
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any
from urllib.parse import quote, urlsplit

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for

from checker import __version__
from checker.changelog import CHANGELOG
from checker.config import Config, load_config
from checker.csv_loader import (SITE_FIELDS, GoogleSheetLoader, LocalLoader, ObjectStorageLoader, Site,
                                describe_cron, merge_site_configs, parse_sites, site_config_record)
from checker.emailjs_notifier import EmailJSNotifier
from checker.evaluator import evaluate, evaluate_delta, open_schedule_windows, schedule_times
from checker.notifiers import IST, SlackWebAPINotifier, format_epoch_ms_ist, format_ist
from checker.service import run_checks
from checker.status_client import StatusClient, status_url
from checker.supabase_store import SupabaseAPIError, SupabaseStore

LOGGER = logging.getLogger("viper.web")
app = Flask(__name__, template_folder="templates")
_initial_config = load_config()
app.secret_key = _initial_config.flask_secret_key
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_initial_config.cookie_secure,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
_run_lock = Lock()


@app.context_processor
def inject_app_version() -> dict[str, str]:
    """Expose the release version (and Render's deployed commit, if any) to every template."""
    commit = os.getenv("RENDER_GIT_COMMIT", "")[:7]
    return {"app_version": __version__, "app_commit": commit}


def _store() -> SupabaseStore:
    """Create a request-scoped Supabase REST client."""
    cfg = load_config()
    return SupabaseStore(cfg.supabase_url, cfg.supabase_service_role_key, cfg.request_timeout)


@app.before_request
def protect_routes() -> Any:
    """Require a bearer token for cron and a session for dashboard routes."""
    cfg = load_config()
    if request.path in {"/healthz", "/login", "/favicon.ico", "/slack/commands", "/slack/events"} or request.path.startswith("/static/"):
        return None
    if request.path.startswith("/internal/run-checks"):
        token = request.headers.get("Authorization", "")
        group = request.path.rsplit("/", 1)[-1]
        secret = (cfg.commerce_trigger_token if group == "commerce" else
                  cfg.enrichment_trigger_token if group == "enrichment" else cfg.run_trigger_token)
        expected = f"Bearer {secret}" if secret else ""
        if not expected or not hmac.compare_digest(token, expected):
            abort(401)
        if request.method != "POST":
            abort(405)
        return None
    if not cfg.dashboard_user or not cfg.dashboard_password or not cfg.flask_secret_key:
        abort(503, description="Dashboard login is not configured")
    if not session.get("viper_authenticated"):
        if request.path.startswith("/api/"):
            return jsonify({"error": "authentication_required", "login_url": url_for("login")}), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    return None


def _safe_next_path(value: str | None) -> str:
    """Accept only same-site relative destinations after login."""
    if not value:
        return url_for("dashboard")
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or not value.startswith("/") or value.startswith("//"):
        return url_for("dashboard")
    return value


def _csrf_token() -> str:
    """Get or create a session-bound CSRF token."""
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def _latest_by_site(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce history to the newest scheduled run per region and site."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda item: (item.get("scheduled_time", ""), item.get("checked_at", "")),
                      reverse=True):
        key = (row.get("region", ""), row.get("site_key", ""))
        if key not in latest:
            latest[key] = row
    return sorted(latest.values(), key=lambda row: (row.get("region", ""), row.get("site_key", "")))


def _configured_sites(cfg, store: SupabaseStore | None = None) -> list[Site]:
    """Load and validate the site's CSV configuration."""
    if cfg.csv_type == "sheets":
        loader = GoogleSheetLoader()
    elif cfg.csv_type in {"s3", "gcs", "object_storage"}:
        loader = ObjectStorageLoader()
    else:
        loader = LocalLoader()
    try:
        content = loader.load(cfg.site_csv_path)
    except Exception:
        LOGGER.exception("could not load configured site CSV")
        sites, errors = [], ["could not load configured site source"]
    else:
        sites, errors = parse_sites(content, cfg.region_hosts)
    for error in errors:
        LOGGER.warning("live status CSV row skipped: %s", error)
    if store is not None:
        try:
            sites, managed_errors = merge_site_configs(sites, store.site_configs(), cfg.region_hosts)
            for error in managed_errors:
                LOGGER.warning("dashboard site configuration skipped: %s", error)
        except SupabaseAPIError:
            raise
    return sites


def _newest_success_timestamp_ms(history: list[dict[str, Any]]) -> int | None:
    """Newest INDEXED timestamp in the feed history, if any."""
    best: int | None = None
    for entry in history:
        try:
            ts = int(float(entry["timeStamp"]))
        except (KeyError, TypeError, ValueError):
            continue
        status = str(entry.get("status", "")).upper()
        code = entry.get("code")
        if status in {"INDEXED", "SUCCESS", "SUCCEEDED"} and code in (None, 200):
            if best is None or ts > best:
                best = ts
    return best


_SCHEDULED_SEVERITY = {"rejected": 0, "failed": 1, "stuck": 2, "missing": 3, "unknown": 4, "pending": 5, "ok": 6}


def _worst_scheduled_full_result(site: Site, history: list[dict[str, Any]], cfg: Config,
                                 *, now: datetime) -> dict[str, Any]:
    """Worst evaluator state across every cron slot still inside its allowance."""
    windows = open_schedule_windows(site, now, cfg.buffer_minutes)
    results = [evaluate(site, history, now, scheduled, boundary,
                        cfg.buffer_minutes, cfg.timestamp_semantics)
               for scheduled, boundary in windows]
    return min(results, key=lambda row: _SCHEDULED_SEVERITY.get(row["state"], 99))


SCHEDULE_ALERT_STATES = {"failed", "rejected", "stuck", "missing", "unknown"}


def _entry_live_snapshot(entry: dict[str, Any], url: str, *, empty_history: bool) -> dict[str, Any]:
    """Map one API history entry to the live-status shape."""
    raw_status = str(entry.get("status", "")).upper()
    code = entry.get("code")
    if raw_status in {"INDEXING", "PROCESSING", "IN_PROGRESS", "ACCEPTED", "QUEUED"}:
        state = "indexing"
    elif raw_status == "REJECTED":
        state = "rejected"
    elif raw_status in {"INDEXED", "SUCCESS", "SUCCEEDED"} and code in (None, 200):
        state = "success"
    elif raw_status in {"FAILED", "ERROR", "ABORTED"} or (code is not None and code != 200 and raw_status):
        state = "failure"
    else:
        state = "no_status"
    return {"state": state, "api_status": entry.get("status", ""), "code": code,
            "timestamp_ms": entry.get("timeStamp"), "status_url": url, "error": "",
            "detail": "" if raw_status else "Latest entry has no status field" if entry else (
                "API returned an empty history" if empty_history else "")}


def _newest_api_snapshot(history: list[dict[str, Any]], url: str) -> dict[str, Any]:
    """Newest status API history entry, unchanged from the original live status page."""
    if not history:
        return {"state": "no_status", "api_status": "", "code": None, "timestamp_ms": None,
                "status_url": url, "error": "", "detail": "API returned an empty history"}
    latest = max(history, key=lambda entry: _timestamp_value(entry.get("timeStamp")))
    return _entry_live_snapshot(latest, url, empty_history=False)


def _schedule_indicator_label(sched: str, last_ok_ms: int | None, now: datetime, *, feed: str) -> str:
    """Plain-language schedule warning shown beside the live API status."""
    if sched == "pending":
        lead = "Waiting for the next scheduled delta run" if feed == "delta" else "Waiting for the next scheduled run"
    elif sched == "missing":
        lead = "No delta indexing since the last expected run" if feed == "delta" else "No indexing for the current schedule"
    elif sched == "stuck":
        lead = "Delta run is stuck past its allowed time" if feed == "delta" else "Run is stuck past its allowed time"
    else:
        lead = f"Scheduled {feed} state: {sched}"
    if last_ok_ms is None:
        return lead
    moment = datetime.fromtimestamp(last_ok_ms / 1000, timezone.utc).astimezone(IST)
    days = (now.astimezone(IST).date() - moment.date()).days
    if days > 0:
        return f"{lead} · last INDEXED {moment.day} {moment:%b} ({days} day{'s' if days != 1 else ''} ago)"
    return f"{lead} · last INDEXED today at {moment:%I:%M %p}".lstrip("0")


def _schedule_feed_indicator(site: Site, history: list[dict[str, Any]], cfg: Config,
                             *, now: datetime | None = None) -> dict[str, Any] | None:
    """Cron check alongside live API data; None when the current schedule slot is healthy."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    _, latest, following = schedule_times(site, now)
    latest_result = evaluate(site, history, now, latest, following,
                             cfg.buffer_minutes, cfg.timestamp_semantics)
    if latest_result["state"] == "ok":
        return None
    worst = _worst_scheduled_full_result(site, history, cfg, now=now)
    sched = worst["state"]
    if sched == "ok":
        return None
    last_ok = _newest_success_timestamp_ms(history)
    return {"state": sched, "label": _schedule_indicator_label(sched, last_ok, now, feed="full"),
            "last_success_ms": last_ok, "overdue_minutes": worst.get("overdue_minutes", 0)}


def _schedule_delta_indicator(site: Site, history: list[dict[str, Any]], cfg: Config,
                              *, now: datetime | None = None) -> dict[str, Any] | None:
    """Delta cron check alongside live API data."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    result = evaluate_delta(site, history, now, cfg.buffer_minutes)
    if result["state"] == "ok":
        return None
    last_ok = _newest_success_timestamp_ms(history)
    sched = result["state"]
    return {"state": sched, "label": _schedule_indicator_label(sched, last_ok, now, feed="delta"),
            "last_success_ms": last_ok, "overdue_minutes": result.get("overdue_minutes", 0)}


def _live_feed_row(site: Site, history: list[dict[str, Any]], cfg: Config, url: str, feed: str,
                   *, now: datetime | None = None) -> dict[str, Any]:
    """Live API snapshot plus an optional schedule indicator."""
    row = _newest_api_snapshot(history, url)
    indicator = (_schedule_delta_indicator if feed == "delta" else _schedule_feed_indicator)(
        site, history, cfg, now=now)
    if indicator:
        row["schedule"] = indicator
    return row


def _live_sites(cfg, store: SupabaseStore | None = None) -> list[dict[str, Any]]:
    """Read configured sites and fetch their current status API snapshots."""
    sites = _configured_sites(cfg, store)

    client = StatusClient(cfg.request_timeout, retries=1)

    def fetch(site):
        url = status_url(cfg.region_hosts[site.region], site.site_key, "full")
        try:
            history = client.fetch(cfg.region_hosts[site.region], site.site_key, "full")
        except Exception as exc:
            full = {"state": "no_status", "api_status": "", "code": None, "timestamp_ms": None,
                    "status_url": url, "error": str(exc), "detail": "Could not fetch the status API"}
        else:
            full = _live_feed_row(site, history, cfg, url, "full")
        row = {"site_key": site.site_key, "region": site.region, "version": site.version, "app": site.app,
               "cron": site.cron, "cron_description": describe_cron(site.cron),
               "delta_cron": site.delta_cron, "delta_cron_description": describe_cron(site.delta_cron) if site.delta else "",
               **full}
        if site.delta:
            delta_url = status_url(cfg.region_hosts[site.region], site.site_key, "delta")
            try:
                delta_history = client.fetch(cfg.region_hosts[site.region], site.site_key, "delta")
            except Exception as exc:
                row["delta"] = {"state": "no_status", "api_status": "", "code": None, "timestamp_ms": None,
                                "status_url": delta_url, "error": str(exc),
                                "detail": "Could not fetch the delta status API"}
            else:
                row["delta"] = _live_feed_row(site, delta_history, cfg, delta_url, "delta")
        else:
            row["delta"] = None
        return row

    rows = []
    with ThreadPoolExecutor(max_workers=max(1, min(cfg.max_workers, 10))) as pool:
        futures = [pool.submit(fetch, site) for site in sites]
        for future in as_completed(futures):
            rows.append(future.result())
    return sorted(rows, key=lambda row: (row["region"], row["site_key"]))


FULL_ATTENTION_STATES = {"failed", "rejected", "stuck", "missing", "unknown", "checker_error"}
DELTA_ATTENTION_STATES = {"failed", "rejected", "stuck", "missing", "unknown", "checker_error"}


def _row_group(full_state: str, delta_state: str | None) -> str:
    """Bucket a site for the overview filters: attention > pending > ok > no_data."""
    if full_state in FULL_ATTENTION_STATES or (delta_state in DELTA_ATTENTION_STATES):
        return "attention"
    if full_state == "pending" or delta_state == "pending":
        return "pending"
    if full_state == "ok":
        return "ok"
    return "no_data"


def _delta_row(cfg, site: Site, recorded: dict[str, Any] | None) -> dict[str, Any]:
    """Return the stored delta observation for a site, or a not-checked placeholder."""
    row = dict(recorded or {})
    row.setdefault("state", "no_data")
    row.setdefault("checked_at", "")
    row.setdefault("latest_entry", None)
    row.setdefault("alert_sent", False)
    row.setdefault("error_message", None)
    row.setdefault("status_url", status_url(cfg.region_hosts[site.region], site.site_key, "delta"))
    return row


OVERVIEW_GROUPS = ["attention", "pending", "ok", "no_data"]
OVERVIEW_LABELS = {"attention": "Needs attention", "pending": "Running", "ok": "Healthy", "no_data": "Not checked yet"}
LIVE_GROUPS = ["attention", "indexing", "success", "no_status"]
LIVE_LABELS = {"attention": "Failing", "indexing": "Indexing", "success": "Succeeded", "no_status": "No status"}
RECENT_RUNS_LENGTH = 12
SITE_RIBBON_LENGTH = 36


def _recent_runs(history: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Last few scheduled runs per site, oldest first, for the overview ribbon."""
    by_site: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for row in history:
        runs = by_site.setdefault((row.get("region", ""), row.get("site_key", "")), {})
        scheduled = row.get("scheduled_time", "")
        if scheduled not in runs or row.get("checked_at", "") > runs[scheduled].get("checked_at", ""):
            runs[scheduled] = row
    return {key: [{"state": run.get("state", "unknown"), "scheduled_time": scheduled}
                  for scheduled, run in sorted(runs.items())][-RECENT_RUNS_LENGTH:]
            for key, runs in by_site.items()}


def _board(rows: list[dict[str, Any]], groups: list[str], labels: dict[str, str]) -> list[tuple[str, str, list]]:
    """Group rows for the site board: (group key, label, member rows)."""
    return [(group, labels[group], [row for row in rows if row["group"] == group]) for group in groups]


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _overview_headline(counts: dict[str, int], total: int) -> str:
    """The overview title states the current finding."""
    if total == 0:
        return "No sites are being monitored yet"
    if counts["attention"]:
        verb = "needs" if counts["attention"] == 1 else "need"
        return f"{counts['attention']} of {_plural(total, 'site')} {verb} attention"
    if counts["no_data"] == total:
        return f"{_plural(total, 'site')} waiting for their first check"
    return f"All {_plural(total, 'site')} are healthy" if counts["ok"] == total else \
        f"No failures across {_plural(total, 'site')}"


def _live_headline(counts: dict[str, int], total: int) -> str:
    """The live page title reflects API failures and schedule indicators."""
    if total == 0:
        return "No sites are configured"
    if counts["attention"]:
        verb = "is" if counts["attention"] == 1 else "are"
        return f"{_plural(counts['attention'], 'site')} {verb} failing right now"
    return f"No failures reported across {_plural(total, 'site')}"


def _timestamp_value(value: Any) -> float:
    """Convert the feed API millisecond timestamp to a sortable number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return -1.0


@app.get("/healthz")
def healthz():
    """Return a lightweight health response for Render and uptime monitors."""
    return jsonify({"status": "ok"})


@app.route("/login", methods=["GET", "POST"])
def login():
    """Show a dedicated sign-in page and establish an authenticated session."""
    cfg = load_config()
    if not cfg.dashboard_user or not cfg.dashboard_password or not cfg.flask_secret_key:
        abort(503, description="Set DASHBOARD_USER, DASHBOARD_PASSWORD, and FLASK_SECRET_KEY")
    destination = _safe_next_path(request.args.get("next") or request.form.get("next"))
    if session.get("viper_authenticated"):
        return redirect(destination)
    error = ""
    if request.method == "POST":
        submitted = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not hmac.compare_digest(submitted, expected):
            abort(400, description="The login form expired. Please try again.")
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if (hmac.compare_digest(username, cfg.dashboard_user)
                and hmac.compare_digest(password, cfg.dashboard_password)):
            session.clear()
            session.permanent = True
            session["viper_authenticated"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(destination)
        error = "That username and password did not match."
    return render_template("login.html", csrf_token=_csrf_token(), next_path=destination, error=error)


@app.post("/logout")
def logout():
    """End the dashboard session after a CSRF-protected form submission."""
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not expected or not hmac.compare_digest(submitted, expected):
        abort(400, description="The logout form expired. Please try again.")
    session.clear()
    return redirect(url_for("login"))


@app.get("/favicon.ico")
def favicon():
    """Serve the Viper icon for browsers that request /favicon.ico directly."""
    return app.send_static_file("icons/favicon-32.png")


@app.errorhandler(SupabaseAPIError)
def handle_supabase_error(error: SupabaseAPIError):
    """Show a safe, actionable data-connection error instead of a raw 500."""
    LOGGER.error("Supabase request failed with HTTP %s", error.status_code)
    if request.path.startswith("/api/"):
        return jsonify({"error": "supabase_unavailable", "message": error.user_message}), 503
    return render_template("error.html", message=error.user_message, status_code=error.status_code,
                           csrf_token=_csrf_token()), 503


@app.errorhandler(404)
def handle_not_found(error):
    """Render the shared not-found page."""
    return render_template("error.html", message="We couldn't find that page.", status_code=404,
                           csrf_token=session.get("csrf_token", "")), 404


@app.errorhandler(503)
def handle_unavailable(error):
    """Render setup guidance for missing dashboard configuration."""
    message = getattr(error, "description", "The service is temporarily unavailable.")
    return render_template("error.html", message=message, status_code=503,
                           csrf_token=session.get("csrf_token", "")), 503


def _start_checks(group: str = "all", slack_response_url: str = "") -> str:
    """Start one checker cycle in the background so the HTTP request can return."""
    if not _run_lock.acquire(blocking=False):
        return "already_running"
    cfg = load_config()

    def _run() -> None:
        try:
            summary = run_checks(cfg, group=group)
            if slack_response_url:
                counts = summary.get("counts", {})
                _send_slack_command_result(slack_response_url,
                    f"Viper Keeper {group} check finished: {counts.get('sites', 0)} sites, "
                    f"{counts.get('alerted', 0)} alerts, {counts.get('delivery_errors', 0)} delivery errors.")
            if summary["counts"].get("delivery_errors", 0):
                LOGGER.error("checker run finished with delivery errors: %s", summary)
            else:
                LOGGER.info("checker run finished: %s", summary)
        except Exception:
            LOGGER.exception("checker run failed")
            if slack_response_url:
                _send_slack_command_result(slack_response_url, "Viper Keeper check failed. See Render logs for details.")
        finally:
            _run_lock.release()

    worker = threading.Thread(target=_run, name="viper-run-checks", daemon=True)
    try:
        worker.start()
    except Exception:
        _run_lock.release()
        raise
    return "started"


def _send_slack_command_result(response_url: str, message: str) -> None:
    try:
        # in_channel: visible to everyone in the conversation where the command was
        # typed (the channel, or the DM). Posted as a new message after the acknowledgement.
        requests.post(response_url, json={"response_type": "in_channel", "replace_original": False,
                                          "text": message}, timeout=10).raise_for_status()
    except requests.RequestException:
        LOGGER.exception("Could not post Slack check result")


@app.post("/internal/run-checks")
def trigger_checks():
    """Start one checker cycle when called by the external scheduler."""
    status = _start_checks()
    if status == "already_running":
        return jsonify({"status": status}), 409
    return jsonify({"status": status}), 202


@app.post("/internal/run-checks/<group>")
def trigger_group_checks(group: str):
    if group not in {"commerce", "enrichment"}:
        abort(404)
    status = _start_checks(group)
    return jsonify({"status": status, "group": group}), (409 if status == "already_running" else 202)


@app.post("/run-checks")
def run_checks_now():
    """Start one checker cycle from the dashboard and return to the overview."""
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not expected or not hmac.compare_digest(submitted, expected):
        abort(400, description="The form expired. Refresh the dashboard and try again.")
    if _start_checks() == "already_running":
        flash("A check is already running.", "error")
    else:
        flash("Check started. Results appear as each site is saved, and this page refreshes every 60 seconds.", "success")
    return redirect(url_for("dashboard"))


@app.post("/notification-groups")
def save_notification_groups():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not expected or not hmac.compare_digest(submitted, expected):
        abort(400, description="The form expired. Refresh the dashboard and try again.")
    store = _store()
    for group in ("commerce", "enrichment"):
        emails = list(dict.fromkeys(x.strip() for x in request.form.get(f"{group}_emails", "").replace(";", ",").split(",") if x.strip()))
        slack_ids = list(dict.fromkeys(x.strip() for x in request.form.get(f"{group}_slack", "").replace(";", ",").split(",") if x.strip()))
        channel_ids = list(dict.fromkeys(x.strip() for x in request.form.get(f"{group}_slack_channels", "").replace(";", ",").split(",") if x.strip()))
        if any(not re.fullmatch(r"[^\s@,]+@[^\s@,]+\.[^\s@,]+", email) for email in emails):
            flash(f"One or more {group} email addresses are invalid.", "error")
            return redirect(url_for("settings"))
        if any(not re.fullmatch(r"[A-Z0-9]+", slack_id) for slack_id in slack_ids):
            flash(f"One or more {group} Slack user IDs are invalid.", "error")
            return redirect(url_for("settings"))
        if any(not re.fullmatch(r"[CG][A-Z0-9]+", channel_id) for channel_id in channel_ids):
            flash(f"One or more {group} Slack channel IDs are invalid (use the channel ID, e.g. C0123ABCD, not its name).", "error")
            return redirect(url_for("settings"))
        store.upsert_notification_group({"group_key": group, "email_recipients": emails,
                                         "slack_recipients": slack_ids, "slack_channels": channel_ids,
                                         "updated_at": datetime.now(timezone.utc).isoformat()})
    flash("Notification recipients saved for Commerce and Enrichment.", "success")
    return redirect(url_for("settings"))


APP_HOME_CACHE_SECONDS = 60
LIVE_EMOJI = {"success": ":large_green_circle:", "indexing": ":large_yellow_circle:",
              "rejected": ":red_circle:", "failure": ":red_circle:", "no_status": ":white_circle:"}
_app_home_cache: dict[str, Any] = {"at": 0.0, "overview": None}
_app_home_lock = Lock()


def _slack_time(value: datetime) -> str:
    """Short IST time for Slack text, e.g. 1 Dec, 4:30 PM IST."""
    value = value.astimezone(IST)
    return f"{value.day} {value:%b}, {value:%I:%M %p}".replace(", 0", ", ") + " IST"


def _short_cron(expression: str) -> str:
    """Compact schedule for Slack, e.g. 'every 30m', 'every 3h', 'daily 02:55'; falls back to the expression."""
    fields = (expression or "").split()
    if len(fields) != 5:
        return expression or ""
    minute, hour, day, month, weekday = fields
    if (day, month, weekday) != ("*", "*", "*"):
        return f"`{expression}`"
    if hour == "*" and minute.startswith("*/") and minute[2:].isdigit():
        return f"every {int(minute[2:])}m"
    if minute.isdigit() and hour in {"*", "*/1"}:
        return "hourly"
    if minute.isdigit() and hour.startswith("*/") and hour[2:].isdigit():
        return f"every {int(hour[2:])}h"
    if minute.isdigit() and hour.isdigit():
        return f"daily {int(hour):02d}:{int(minute):02d}"
    return f"`{expression}`"


def _feed_status(snapshot: dict[str, Any]) -> str:
    """Emoji, API status and code, e.g. ':red_circle: FAILED 400'."""
    if snapshot.get("error"):
        return ":warning: API unavailable"
    code = snapshot.get("code")
    return (f"{LIVE_EMOJI.get(snapshot.get('state'), ':white_circle:')} "
            f"{snapshot.get('api_status') or 'no status'}{f' {code}' if code is not None else ''}")


def _feed_when(snapshot: dict[str, Any], cron: str, now: datetime) -> list[str]:
    """When the newest entry happened (time if today, date if older) and the schedule."""
    parts = []
    try:
        moment = datetime.fromtimestamp(float(snapshot.get("timestamp_ms")) / 1000, timezone.utc).astimezone(IST)
        same_day = moment.date() == now.astimezone(IST).date()
        parts.append(f"{moment:%I:%M %p}".lstrip("0") if same_day else f"{moment.day} {moment:%b}")
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    if cron:
        parts.append(_short_cron(cron))
    return parts


def _cached_live_overview(cfg) -> dict[str, Any]:
    """Live overview for Slack Home, reused for a minute so repeated opens don't refetch every API."""
    with _app_home_lock:
        if _app_home_cache["overview"] is None or time.monotonic() - _app_home_cache["at"] > APP_HOME_CACHE_SECONDS:
            try:
                store = _store()
            except Exception:
                store = None
            _app_home_cache["overview"] = _live_overview(cfg, store)
            _app_home_cache["at"] = time.monotonic()
        return _app_home_cache["overview"]


def _app_home_loading_view() -> dict[str, Any]:
    return {"type": "home", "blocks": [
        {"type": "header", "text": {"type": "plain_text", "text": "Checking live status…"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            "Calling every site's status APIs. This takes a few seconds."}]}]}


GROUP_EMOJI = {"attention": ":red_circle:", "indexing": ":large_yellow_circle:",
               "success": ":large_green_circle:", "no_status": ":white_circle:"}
FIELDS_PER_SECTION = 10  # Slack's limit for section fields; shown as two columns
SITE_KEY_PREFIX = "ss-unbxd-"


def _display_name(site_key: str) -> str:
    """Shorter label for Slack; the link still points at the full site key's API."""
    return site_key[len(SITE_KEY_PREFIX):] if site_key.startswith(SITE_KEY_PREFIX) else site_key


def _app_home_field(row: dict[str, Any], group: str, now: datetime) -> str:
    """One site as a small card: linked name, then region, (status), time and schedule, then delta if any."""
    details = [row["region"]]
    if group != "success" or row.get("error"):
        details.append(_feed_status(row))
    details += _feed_when(row, row.get("cron", ""), now)
    lines = [f"*<{row['status_url']}|{_display_name(row['site_key'])}>*", "  ·  ".join(details)]
    if row.get("schedule"):
        lines.append(f":warning: {row['schedule']['label']}")
    if row.get("delta"):
        delta = row["delta"]
        lines.append("  ·  ".join([f"<{delta['status_url']}|Delta> {_feed_status(delta)}",
                                   *_feed_when(delta, row.get("delta_cron", ""), now)]))
        if delta.get("schedule"):
            lines.append(f":warning: {delta['schedule']['label']}")
    return "\n".join(lines)


def _app_home_view(overview: dict[str, Any], dashboard_url: str) -> dict[str, Any]:
    """Block Kit view for the Slack Home tab: sites as a two-column grid, grouped by live status."""
    rows = overview["rows"]
    fetched_at = datetime.fromisoformat(overview["refreshed_at"])
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": overview["headline"]}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            f"Live from the status APIs at {_slack_time(fetched_at)}  ·  Schedule warnings when a cron slot is late  ·  "
            "Reopen to refresh  ·  Times IST, schedules UTC"}]},
    ]
    if dashboard_url:
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Open dashboard"},
             "url": dashboard_url, "style": "primary"},
            {"type": "button", "text": {"type": "plain_text", "text": "Docs"}, "url": f"{dashboard_url}/docs"}]})
    for group in LIVE_GROUPS:
        members = [row for row in rows if row["group"] == group]
        if not members:
            continue
        blocks.append({"type": "divider"})
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text":
            f"{GROUP_EMOJI[group]}  *{LIVE_LABELS[group]}*  ·  {len(members)}"}})
        fields = [{"type": "mrkdwn", "text": _app_home_field(row, group, fetched_at)} for row in members]
        for start in range(0, len(fields), FIELDS_PER_SECTION):
            blocks.append({"type": "section", "fields": fields[start:start + FIELDS_PER_SECTION]})
    if len(blocks) > 100:  # Slack's limit per Home view; only reachable with several hundred sites
        blocks = blocks[:99] + [{"type": "context", "elements": [{"type": "mrkdwn", "text":
                                 "More sites on the dashboard's Live status page."}]}]
    if not rows:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "No sites are configured yet."}})
    return {"type": "home", "blocks": blocks}


def _views_publish(cfg, user_id: str, view: dict[str, Any]) -> None:
    try:
        response = requests.post("https://slack.com/api/views.publish",
                                 headers={"Authorization": f"Bearer {cfg.slack_bot_token}"},
                                 json={"user_id": user_id, "view": view}, timeout=10)
        result = response.json() if response.ok else {"ok": False, "error": f"HTTP {response.status_code}"}
        if not result.get("ok"):
            LOGGER.error("Slack views.publish failed: %s", result.get("error", "unknown_error"))
    except (requests.RequestException, ValueError) as exc:
        LOGGER.error("Slack views.publish request failed (%s)", type(exc).__name__)


def _publish_app_home(cfg, user_id: str) -> None:
    """Show a loading view if the live data must be fetched, then publish the live status view."""
    if not cfg.slack_bot_token:
        LOGGER.error("Slack Home not published: SLACK_BOT_TOKEN is not set")
        return
    fresh = (_app_home_cache["overview"] is not None
             and time.monotonic() - _app_home_cache["at"] <= APP_HOME_CACHE_SECONDS)
    if not fresh:
        _views_publish(cfg, user_id, _app_home_loading_view())
    try:
        view = _app_home_view(_cached_live_overview(cfg), cfg.dashboard_url)
    except Exception:
        LOGGER.exception("could not build Slack Home view")
        view = {"type": "home", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text":
                ":warning: Viper Keeper could not load live status right now. Try reopening this tab shortly."}}]}
    _views_publish(cfg, user_id, view)


SLASH_USAGE = ("Usage: `/viper-check [shopify|enrichment]` to run checks, or "
               "`/viper-check status <site key or part of it> [full|delta]` for the latest status.")
STATUS_MATCH_LIMIT = 5


def _valid_slack_response_url(response_url: str) -> bool:
    """Accept only Slack's own slash-command response URLs."""
    parsed = urlsplit(response_url)
    return (parsed.scheme == "https" and parsed.hostname in {"hooks.slack.com", "hooks.slack-gov.com"}
            and parsed.path.startswith("/commands/"))


def _parse_status_command(text: str) -> tuple[str, str] | str:
    """Parse `status <site-key-part> [full|delta]`; return (query, feed) or a usage message."""
    parts = text.split()[1:]
    feed = "full"
    if len(parts) == 2 and parts[1].lower() in {"full", "delta"}:
        feed = parts.pop().lower()
    if len(parts) != 1:
        return "Usage: `/viper-check status <site key or part of it> [full|delta]` (default: full)"
    return parts[0], feed


def _match_sites(sites: list[Site], query: str) -> list[Site]:
    """Find configured sites by exact or case-insensitive partial site key."""
    needle = query.lower()
    exact = [site for site in sites if site.site_key.lower() == needle]
    return exact or [site for site in sites if needle in site.site_key.lower()]


def _status_command_text(cfg, sites: list[Site], query: str, feed: str) -> str:
    """Build the Slack reply for a status lookup."""
    matches = _match_sites(sites, query)
    if not matches:
        return f"No configured site key matches `{query}`."
    if len(matches) > STATUS_MATCH_LIMIT:
        listed = "\n".join(f"• `{site.site_key}` ({site.region})" for site in matches[:10])
        more = f"\n…and {len(matches) - 10} more" if len(matches) > 10 else ""
        return (f"{len(matches)} site keys match `{query}`. Be more specific:\n{listed}{more}")
    client = StatusClient(cfg.request_timeout, retries=1)
    blocks = []
    for site in matches:
        host = cfg.region_hosts[site.region]
        url = status_url(host, site.site_key, feed)
        schedule = (f"{describe_cron(site.delta_cron)} · max {site.delta_max_duration_minutes} min"
                    if feed == "delta" and site.delta else
                    "delta not enabled in Viper Keeper for this site" if feed == "delta" else
                    f"{describe_cron(site.cron)} · max {site.max_duration_minutes} min")
        header = f"*{site.site_key}* · {site.region} · {site.app} · {feed} feed\nSchedule: {schedule}"
        try:
            history = client.fetch(host, site.site_key, feed)
        except Exception as exc:
            blocks.append(f"{header}\n:warning: Could not fetch the status API: {exc}\n<{url}|Open status API>")
            continue
        latest = max(history, key=lambda entry: _timestamp_value(entry.get("timeStamp")), default=None)
        if latest is None:
            blocks.append(f"{header}\nNo {feed} entries returned by the API.\n<{url}|Open status API>")
            continue
        code = latest.get("code")
        lines = [header,
                 f"Status: *{latest.get('status', 'unknown')}*{f' · {code}' if code is not None else ''}",
                 f"API timestamp: {format_epoch_ms_ist(latest.get('timeStamp'))}"]
        if latest.get("productCount") is not None:
            lines.append(f"Products: {latest['productCount']}")
        if latest.get("message"):
            lines.append(f"Message: {latest['message']}")
        lines.append(f"<{url}|Open status API>")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _answer_status_command(cfg, query: str, feed: str, response_url: str) -> None:
    """Look up the latest status in the background and post it to Slack."""
    try:
        try:
            store = _store()
        except Exception:
            store = None
        try:
            sites = _configured_sites(cfg, store)
        except SupabaseAPIError:
            sites = _configured_sites(cfg, None)
        message = _status_command_text(cfg, sites, query, feed)
    except Exception:
        LOGGER.exception("status command failed")
        message = "Viper Keeper could not look up that status. See Render logs for details."
    _send_slack_command_result(response_url, message)


def _slack_request_is_valid(cfg) -> bool:
    """Verify Slack's request signature and reject requests older than five minutes."""
    raw_body = request.get_data(cache=True)
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    signature = request.headers.get("X-Slack-Signature", "")
    try:
        valid_time = abs(time.time() - int(timestamp)) <= 300
    except (ValueError, TypeError):
        valid_time = False
    base = b"v0:" + timestamp.encode("ascii", errors="ignore") + b":" + raw_body
    expected = "v0=" + hmac.new(cfg.slack_signing_secret.encode(), base, "sha256").hexdigest()
    return bool(cfg.slack_signing_secret) and valid_time and hmac.compare_digest(expected, signature)


@app.post("/slack/events")
def slack_events():
    """Slack Events API: URL verification, and the app Home tab on app_home_opened."""
    cfg = load_config()
    if not _slack_request_is_valid(cfg):
        abort(401)
    payload = request.get_json(silent=True) or {}
    if payload.get("type") == "url_verification":
        return jsonify({"challenge": payload.get("challenge", "")})
    event = payload.get("event") or {}
    if (payload.get("type") == "event_callback" and event.get("type") == "app_home_opened"
            and event.get("tab", "home") == "home" and event.get("user")):
        # Slack needs an answer within 3 seconds; build and publish the view in the background.
        threading.Thread(target=_publish_app_home, args=(cfg, event["user"]),
                         name="viper-app-home", daemon=True).start()
    return "", 200


@app.post("/slack/commands")
def slack_command():
    cfg = load_config()
    if not _slack_request_is_valid(cfg):
        abort(401)
    if request.form.get("command") != "/viper-check":
        abort(400)
    # Any member of the workspace may use the command; the request signature above
    # proves it came from Slack. Usage errors are ephemeral (only the typer sees
    # them); acknowledgements and results are posted to the conversation.
    text = request.form.get("text", "").strip()
    if text.lower().split()[:1] == ["status"]:
        parsed_status = _parse_status_command(text)
        if isinstance(parsed_status, str):
            return jsonify({"response_type": "ephemeral", "text": parsed_status})
        query, feed = parsed_status
        response_url = request.form.get("response_url", "")
        if not _valid_slack_response_url(response_url):
            abort(400)
        worker = threading.Thread(target=_answer_status_command, args=(cfg, query, feed, response_url),
                                  name="viper-status-command", daemon=True)
        worker.start()
        return jsonify({"response_type": "in_channel",
                        "text": f"Looking up the latest {feed} status for `{query}`…"})
    category = text.lower()
    group = {"shopify": "commerce", "commerce": "commerce", "bigcommerce": "commerce",
             "enrichment": "enrichment", "": "all"}.get(category)
    if group is None:
        return jsonify({"response_type": "ephemeral", "text": SLASH_USAGE})
    response_url = request.form.get("response_url", "")
    if not _valid_slack_response_url(response_url):
        abort(400)
    status = _start_checks(group, response_url)
    reply = "A check is already running." if status == "already_running" else f"Viper Keeper {group} check started; results will appear on the dashboard."
    return jsonify({"response_type": "in_channel", "text": reply})


def _overview(cfg, store) -> dict[str, Any]:
    """Latest full and delta state for every configured site; shared by the dashboard and Slack Home."""
    history = store.latest_runs()
    recorded = {(row.get("region", ""), row.get("site_key", "")): row for row in _latest_by_site(history)}
    recent = _recent_runs(history)
    delta_recorded = ({(row.get("region", ""), row.get("site_key", "")): row for row in store.delta_runs()}
                      if hasattr(store, "delta_runs") else {})
    rows = []
    for site in _configured_sites(cfg, store):
        key = (site.region, site.site_key)
        row = dict(recorded.get(key, {}))
        row.update({"site_key": site.site_key, "region": site.region, "version": site.version,
                    "app": site.app, "cron": site.cron, "cron_description": describe_cron(site.cron),
                    "max_duration_minutes": site.max_duration_minutes,
                    "delta": site.delta, "delta_cron": site.delta_cron,
                    "delta_max_duration_minutes": site.delta_max_duration_minutes,
                    "delta_cron_description": describe_cron(site.delta_cron) if site.delta else "",
                    "delta_run": _delta_row(cfg, site, delta_recorded.get(key)) if site.delta else None})
        row.setdefault("state", "no_data")
        row.setdefault("scheduled_time", "")
        row.setdefault("checked_at", "")
        row.setdefault("latest_entry", None)
        row.setdefault("alert_sent", False)
        row.setdefault("status_url", status_url(cfg.region_hosts[site.region], site.site_key))
        row["app_group"] = "enrichment" if site.app == "enrichment" else "commerce"
        row["group"] = _row_group(row["state"], row["delta_run"]["state"] if row["delta_run"] else None)
        row["recent_runs"] = recent.get(key, [])
        rows.append(row)
    rows.sort(key=lambda row: (OVERVIEW_GROUPS.index(row["group"]), row["site_key"].lower()))
    board = _board(rows, OVERVIEW_GROUPS, OVERVIEW_LABELS)
    counts = {group: len(members) for group, _, members in board}
    return {"rows": rows, "board": board, "counts": counts, "headline": _overview_headline(counts, len(rows)),
            "last_checked": max((r.get("checked_at", "") for r in rows), default="")}


@app.get("/")
def dashboard():
    """Render current site status table from Supabase."""
    cfg = load_config()
    return render_template("index.html", **_overview(cfg, _store()), csrf_token=_csrf_token(),
                           region_options=sorted(cfg.region_hosts.items()))


@app.get("/changelog")
def changelog():
    """Release notes, newest first."""
    releases = []
    for release in CHANGELOG:
        try:
            released = datetime.strptime(release["date"], "%Y-%m-%d")
            label = f"{released.day} {released:%B %Y}"
        except ValueError:
            label = release["date"]
        releases.append({**release, "date_label": label})
    return render_template("changelog.html", releases=releases, csrf_token=_csrf_token())


@app.get("/docs")
def docs():
    """Feature, command and configuration reference for operators."""
    cfg = load_config()
    return render_template("docs.html", csrf_token=_csrf_token(), buffer_minutes=cfg.buffer_minutes,
                           alert_channel=cfg.alert_channel, region_hosts=sorted(cfg.region_hosts.items()),
                           recent_runs_length=RECENT_RUNS_LENGTH, status_match_limit=STATUS_MATCH_LIMIT)


TEST_KINDS = {"slack_user": "Slack user", "slack_channel": "Slack channel", "email": "Email"}
TEST_TARGET_PATTERNS = {"slack_user": r"[A-Z0-9]+", "slack_channel": r"[CG][A-Z0-9]+",
                        "email": r"[^\s@,]+@[^\s@,]+\.[^\s@,]+"}
TEST_SEND_LIMIT = 50


def _send_test_message(cfg, kind: str, target: str) -> tuple[bool, str]:
    """Send one test message to a single Slack user, Slack channel or email address."""
    now = datetime.now(timezone.utc)
    subject = "Viper Keeper test alert"
    body = (f"This is a test from the Viper Keeper dashboard, sent at {format_ist(now)}. "
            f"If you can read it, Viper Keeper alerts reach this {TEST_KINDS[kind].lower()}. No action needed.")
    try:
        if kind in {"slack_user", "slack_channel"}:
            if not cfg.slack_bot_token:
                return False, "SLACK_BOT_TOKEN is not set in Render"
            users, channels = ([target], []) if kind == "slack_user" else ([], [target])
            SlackWebAPINotifier(cfg.slack_bot_token, users, channels).send(subject, body)
        else:
            # Only the address under test: CC and BCC from the environment are left out.
            email_cfg = Config(**{**cfg.__dict__, "emailjs_to_email": target,
                                  "emailjs_cc_emails": [], "emailjs_bcc_emails": []})
            EmailJSNotifier(email_cfg).send(subject, body, {"state": "test", "site_key": "(test message)",
                                                            "checked_at": format_ist(now)})
    except Exception as exc:  # report the provider's reason on the page
        return False, str(exc)
    return True, "Sent"


def _test_targets(group_settings: dict[str, dict[str, Any]], group: str) -> list[tuple[str, str]]:
    """Every saved recipient of one group as (kind, target)."""
    settings = group_settings.get(group, {})
    return ([("slack_user", value) for value in settings.get("slack_recipients") or []]
            + [("slack_channel", value) for value in settings.get("slack_channels") or []]
            + [("email", value) for value in settings.get("email_recipients") or []])


@app.route("/test-delivery", methods=["GET", "POST"])
def test_delivery():
    """Send test messages to saved or typed recipients and show the result for each."""
    cfg = load_config()
    group_settings = {row["group_key"]: row for row in _store().notification_groups()}
    results: list[dict[str, Any]] = []
    error = ""
    if request.method == "POST":
        submitted = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not hmac.compare_digest(submitted, expected):
            abort(400, description="The form expired. Refresh the page and try again.")
        group = request.form.get("group", "")
        if group in {"commerce", "enrichment"}:
            targets = _test_targets(group_settings, group)
        elif group == "fallback":
            targets = [("slack_channel", value) for value in cfg.slack_channel_ids]
        else:
            targets = [(request.form.get("kind", ""), request.form.get("target", "").strip())]
        for kind, target in targets[:TEST_SEND_LIMIT]:
            if kind not in TEST_KINDS or not re.fullmatch(TEST_TARGET_PATTERNS[kind], target):
                results.append({"kind": TEST_KINDS.get(kind, "Unknown"), "target": target, "ok": False,
                                "message": "Not a valid " + TEST_KINDS.get(kind, "recipient").lower()
                                           + (" ID (use capitals, e.g. U0123ABCD or C0123ABCD)" if kind != "email" else "")})
                continue
            ok, message = _send_test_message(cfg, kind, target)
            results.append({"kind": TEST_KINDS[kind], "target": target, "ok": ok, "message": message})
        if not targets:
            error = "That group has no saved recipients yet. Add them on the Settings page first."
    email_ready = all((cfg.emailjs_service_id, cfg.emailjs_template_id, cfg.emailjs_public_key))
    return render_template("test_delivery.html", csrf_token=_csrf_token(), results=results, error=error,
                           groups=[(key, title, _test_targets(group_settings, key))
                                   for key, title in (("commerce", "Commerce"), ("enrichment", "Enrichment"))],
                           fallback_channels=cfg.slack_channel_ids, kinds=TEST_KINDS,
                           alert_channel=cfg.alert_channel, slack_ready=bool(cfg.slack_bot_token),
                           email_ready=email_ready)


@app.get("/settings")
def settings():
    """Alert recipients per group and Slack setup reference."""
    cfg = load_config()
    store = _store()
    group_settings = {row["group_key"]: row for row in store.notification_groups()}
    return render_template("settings.html", group_settings=group_settings, csrf_token=_csrf_token(),
                           alert_channel=cfg.alert_channel, slack_bot_configured=bool(cfg.slack_bot_token),
                           fallback_channels=cfg.slack_channel_ids)


@app.post("/sites")
def add_site():
    """Validate and add a site configuration from the dashboard form."""
    submitted_csrf = request.form.get("csrf_token", "")
    expected_csrf = session.get("csrf_token", "")
    if not expected_csrf or not hmac.compare_digest(submitted_csrf, expected_csrf):
        abort(400, description="The form expired. Refresh the dashboard and try again.")

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=SITE_FIELDS)
    writer.writeheader()
    writer.writerow({field: request.form.get(field, "").strip() for field in SITE_FIELDS})
    cfg = load_config()
    sites, errors = parse_sites(output.getvalue(), cfg.region_hosts)
    if errors or not sites:
        flash("Could not add site: " + "; ".join(errors or ["enter valid site details"]), "error")
        return redirect(url_for("dashboard"))

    site = sites[0]
    store = _store()
    if any(item.region == site.region and item.site_key == site.site_key
           for item in _configured_sites(cfg, store)):
        flash(f"{site.site_key} is already configured for region {site.region}.", "error")
        return redirect(url_for("dashboard"))
    try:
        store.upsert_site_config(site_config_record(site, is_enabled=True))
    except SupabaseAPIError as exc:
        if exc.status_code == 409:
            flash(f"{site.site_key} is already configured for region {site.region}.", "error")
        else:
            flash(f"Could not save site configuration: {exc.user_message}", "error")
        return redirect(url_for("dashboard"))
    flash(f"Added {site.site_key} ({site.region}). It will be checked on the next scheduled run.", "success")
    return redirect(url_for("dashboard"))


@app.post("/sites/<region>/<site_key>/delete")
def delete_site(region: str, site_key: str):
    """Stop monitoring a site while preserving its run history."""
    submitted_csrf = request.form.get("csrf_token", "")
    expected_csrf = session.get("csrf_token", "")
    if not expected_csrf or not hmac.compare_digest(submitted_csrf, expected_csrf):
        abort(400, description="The form expired. Refresh the dashboard and try again.")

    cfg = load_config()
    store = _store()
    site = next((item for item in _configured_sites(cfg, store)
                 if item.region == region and item.site_key == site_key), None)
    if site is None:
        flash(f"{site_key} is not currently being monitored in {region}.", "error")
        return redirect(url_for("dashboard"))
    try:
        store.upsert_site_config(site_config_record(site, is_enabled=False))
    except SupabaseAPIError as exc:
        flash(f"Could not remove site: {exc.user_message}", "error")
        return redirect(url_for("dashboard"))
    flash(f"Removed {site_key} ({region}) from monitoring. Existing run history was kept.", "success")
    return redirect(url_for("dashboard"))


@app.get("/live-status")
def live_status():
    """Fetch and display the latest status API entry for every CSV site."""
    return render_template("live_status.html", **_live_overview(load_config(), _store()), csrf_token=_csrf_token())


def _live_overview(cfg, store) -> dict[str, Any]:
    """Live status API results for every site, grouped; shared by the Live status page and Slack Home."""
    rows = _live_sites(cfg, store)
    for row in rows:
        delta = row.get("delta") or {}
        delta_state = delta.get("state")
        schedule = row.get("schedule") or {}
        delta_schedule = delta.get("schedule") or {}
        row["app_group"] = "enrichment" if row["app"] == "enrichment" else "commerce"
        schedule_bad = (schedule.get("state") in SCHEDULE_ALERT_STATES
                        or delta_schedule.get("state") in SCHEDULE_ALERT_STATES)
        if row["state"] in {"failure", "rejected"} or delta_state in {"failure", "rejected"}:
            row["group"] = "attention"
        elif schedule_bad:
            row["group"] = "attention"
        elif row["state"] == "indexing" or delta_state == "indexing":
            row["group"] = "indexing"
        elif row["state"] == "success":
            row["group"] = "success"
        else:
            row["group"] = "no_status"
    rows.sort(key=lambda row: (LIVE_GROUPS.index(row["group"]), row["site_key"].lower()))
    board = _board(rows, LIVE_GROUPS, LIVE_LABELS)
    counts = {group: len(members) for group, _, members in board}
    return {"rows": rows, "counts": counts, "board": board, "headline": _live_headline(counts, len(rows)),
            "refreshed_at": datetime.now(timezone.utc).isoformat()}


@app.get("/site/<site_key>")
def site_detail(site_key: str):
    """Render recent runs, including a helpful page before the first check."""
    region = request.args.get("region", "")
    cfg = load_config()
    store = _store()
    history = store.site_history(site_key, region)
    configured_site = next((site for site in _configured_sites(cfg, store)
                            if site.site_key == site_key and (not region or site.region == region)), None)
    if not history:
        if not configured_site:
            abort(404)
        status_url = f"https://{cfg.region_hosts[configured_site.region]}/api/{site_key}/catalog/status"
        history = [{"site_key": site_key, "region": configured_site.region,
                    "version": configured_site.version, "app": configured_site.app,
                    "cron": configured_site.cron, "cron_description": describe_cron(configured_site.cron),
                    "state": "no_data", "scheduled_time": "", "checked_at": "",
                    "latest_entry": None, "alert_sent": False, "status_url": status_url}]
    elif configured_site:
        for row in history:
            row["cron"] = configured_site.cron
            row["cron_description"] = describe_cron(configured_site.cron)
    delta_run = None
    if configured_site and configured_site.delta:
        recorded = (store.get_delta_run(configured_site.region, site_key)
                    if hasattr(store, "get_delta_run") else None)
        delta_run = _delta_row(cfg, configured_site, recorded)
        delta_run.update({"delta_cron": configured_site.delta_cron,
                          "delta_cron_description": describe_cron(configured_site.delta_cron),
                          "delta_max_duration_minutes": configured_site.delta_max_duration_minutes})
    ribbon = [] if history[0]["state"] == "no_data" and not history[0]["scheduled_time"] else \
        sorted(history, key=lambda row: row.get("scheduled_time", ""))[-SITE_RIBBON_LENGTH:]
    return render_template("site.html", site_key=site_key, region=region or history[0].get("region"),
                           rows=history, ribbon=ribbon, delta_run=delta_run, csrf_token=_csrf_token())


@app.get("/api/sites")
def sites_api():
    """Return latest status record per site as JSON."""
    return jsonify(_latest_by_site(_store().latest_runs()))


@app.get("/api/sites/<site_key>")
def site_api(site_key: str):
    """Return a site's recent run history as JSON."""
    return jsonify(_store().site_history(site_key, request.args.get("region", "")))
