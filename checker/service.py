"""Run scheduled status checks, alerts and Supabase persistence."""
from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from datetime import timedelta
from typing import Any

from checker.config import Config
from checker.csv_loader import LocalLoader, ObjectStorageLoader, GoogleSheetLoader, merge_site_configs, parse_sites
from checker.emailjs_notifier import EmailJSNotifier
from checker.evaluator import evaluate, evaluate_delta, open_schedule_windows, schedule_times
from checker.notifiers import (SlackWebhookNotifier, SlackWebAPINotifier, alert_text, delta_alert_text,
                               expected_cause, format_epoch_ms_ist, format_ist)
from checker.status_client import StatusClient, status_url as build_status_url
from checker.supabase_store import SupabaseStore

LOGGER = logging.getLogger("viper.service")
ALERT_STATES = {"failed", "rejected", "stuck", "missing", "unknown"}


def _digest(parts: list[str]) -> str:
    """Build a stable opaque key for one alert event."""
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _loader(cfg: Config):
    """Select a CSV source loader from configured source type."""
    if cfg.csv_type == "sheets":
        return GoogleSheetLoader()
    if cfg.csv_type in {"s3", "gcs", "object_storage"}:
        return ObjectStorageLoader()
    return LocalLoader()


class PartialDeliveryError(RuntimeError):
    """One or more alert channels failed after another channel may have sent."""

    def __init__(self, message: str, delivered: bool) -> None:
        self.delivered = delivered
        super().__init__(message)


def _notifiers(cfg: Config) -> dict[str, Any]:
    """Build the alert channels selected by ALERT_CHANNEL."""
    channels: dict[str, Any] = {}
    if cfg.alert_channel in {"email", "both"}:
        channels["emailjs"] = EmailJSNotifier(cfg)
    if cfg.alert_channel in {"slack", "both"}:
        if cfg.slack_bot_token and (cfg.slack_recipient_ids or cfg.slack_channel_ids):
            channels["slack"] = SlackWebAPINotifier(cfg.slack_bot_token, cfg.slack_recipient_ids,
                                                    cfg.slack_channel_ids)
        elif cfg.slack_webhook_url:
            channels["slack"] = SlackWebhookNotifier(cfg.slack_webhook_url)
        else:
            raise ValueError("Set SLACK_BOT_TOKEN and SLACK_RECIPIENT_IDS or SLACK_CHANNEL_IDS "
                             "when ALERT_CHANNEL is slack or both")
    return channels


def _group_notifiers(cfg: Config, group_settings: dict[str, dict[str, Any]], app: str) -> dict[str, Any]:
    group = "enrichment" if app == "enrichment" else "commerce"
    settings = group_settings.get(group, {})
    channels: dict[str, Any] = {}
    if cfg.alert_channel in {"email", "both"} and settings.get("email_recipients"):
        group_cfg = Config(**{**cfg.__dict__, "emailjs_to_email": ", ".join(settings["email_recipients"])})
        channels["emailjs"] = EmailJSNotifier(group_cfg)
    slack_users = settings.get("slack_recipients") or []
    # Group channels win; fall back to SLACK_CHANNEL_IDS when the group has none.
    slack_channels = settings.get("slack_channels") or cfg.slack_channel_ids
    if cfg.alert_channel in {"slack", "both"} and (slack_users or slack_channels) and cfg.slack_bot_token:
        channels["slack"] = SlackWebAPINotifier(cfg.slack_bot_token, slack_users, slack_channels)
    return channels


def _deliver(store: SupabaseStore, notifiers: dict[str, Any], *, key: str,
             record: dict[str, Any], subject: str, body: str,
             details: dict[str, Any] | None = None, dry_run: bool = False) -> bool:
    """Send once per channel and persist channel and aggregate delivery records."""
    if dry_run:
        LOGGER.info("DRY_RUN alert subject=%s body=%s", subject, body)
        return False
    if not notifiers:
        raise RuntimeError("No alert channels configured")
    aggregate_record = store.get_delivery(key)
    # Before per-channel keys were introduced, the aggregate key represented a
    # successful EmailJS delivery. Treat that legacy record as email-only so
    # newly enabled Slack can still receive the existing alert episode.
    legacy_email_delivery = bool(aggregate_record and ":" not in aggregate_record.get("kind", ""))
    previously_delivered = False
    delivered_now = False
    failures: list[str] = []
    for channel, notifier in notifiers.items():
        channel_key = _digest([key, "channel", channel])
        if store.get_delivery(channel_key):
            previously_delivered = True
            continue
        if legacy_email_delivery and channel == "emailjs":
            previously_delivered = True
            continue
        try:
            notifier.send(subject, body, details)
        except Exception as exc:
            failures.append(f"{channel}: {exc}")
            continue
        store.insert_delivery({**record, "dedupe_key": channel_key,
                               "kind": f"{record['kind']}:{channel}",
                               "subject": subject, "message": body,
                               "sent_at": datetime.now(timezone.utc).isoformat()})
        delivered_now = True
    if failures:
        raise PartialDeliveryError("; ".join(failures), previously_delivered or delivered_now)
    if not aggregate_record:
        store.insert_delivery({**record, "dedupe_key": key,
                               "kind": f"{record['kind']}:all",
                               "subject": subject, "message": body,
                               "sent_at": datetime.now(timezone.utc).isoformat()})
    return previously_delivered or delivered_now


def _send_recovery(store: SupabaseStore, notifiers: dict[str, Any], *, site: Any,
                   incident_state: str, incident_scheduled: datetime,
                   recovered_scheduled: datetime, latest_entry: dict[str, Any],
                   checked_at: datetime, episode_key: str, status_url: str,
                   dry_run: bool = False, email_recipients: list[str] | None = None) -> bool:
    """Notify that a later successful run recovered an earlier run incident."""
    incident_time = format_ist(incident_scheduled)
    recovered_time = format_ist(recovered_scheduled)
    api_status = latest_entry.get("status") or "success"
    api_code = latest_entry.get("code")
    recovery_key = _digest([episode_key, "recovered"])
    if incident_scheduled == recovered_scheduled:
        body = (f"The scheduled run at {incident_time} previously showed {incident_state} and has now succeeded.\n"
                f"Latest API status: {api_status}"
                f"{f' · {api_code}' if api_code is not None else ''}.\n"
                f"Current indexing status is recovered.\nStatus URL: {status_url}")
    else:
        body = (f"The scheduled run at {incident_time} was {incident_state}.\n"
                f"A later run scheduled at {recovered_time} succeeded.\n"
                f"Latest API status: {api_status}"
                f"{f' · {api_code}' if api_code is not None else ''}.\n"
                f"Current indexing status is recovered.\nStatus URL: {status_url}")
    details = {
        "site_key": site.site_key, "region": site.region,
        "version": site.version, "app": site.app,
        "state": "recovered", "incident_state": incident_state,
        "scheduled_time": incident_time,
        "recovered_by_scheduled_time": recovered_time,
        "checked_at": format_ist(checked_at),
        "api_timestamp": format_epoch_ms_ist(latest_entry.get("timeStamp")),
        "latest_status": api_status,
        "expected_cause": expected_cause(incident_state),
        "status_url": status_url,
        "_email_recipients": ", ".join(email_recipients or []),
    }
    return _deliver(
        store, notifiers, key=recovery_key,
        record={"region": site.region, "site_key": site.site_key,
                "scheduled_time": incident_scheduled.isoformat(), "kind": "recovered"},
        subject=f"Indexing alert: recovered - {site.site_key} [{site.region}]",
        body=body, details=details, dry_run=dry_run,
    )


def _check_delta(store: SupabaseStore, notifiers: dict[str, Any], cfg: Config, site: Any,
                 history: list[dict[str, Any]], checked_at: datetime,
                 email_recipients: list[str]) -> dict[str, Any]:
    """Evaluate the latest delta upload, alert once per failure episode, and send recovery."""
    status_url = build_status_url(cfg.region_hosts[site.region], site.site_key, "delta")
    result = evaluate_delta(site, history, checked_at, cfg.buffer_minutes)
    state = result["state"]
    entry = result.get("latest_entry") or {}
    prior = store.get_delta_run(site.region, site.site_key) or {}
    prior_state, prior_episode = prior.get("state"), prior.get("alert_episode_key")
    record = {
        "region": site.region, "site_key": site.site_key, "version": site.version, "app": site.app,
        "checked_at": checked_at.isoformat(), "state": state, "status_url": status_url,
        "scheduled_time": result["scheduled_time"].isoformat(),
        "latest_entry": entry or None, "alert_sent": bool(prior.get("alert_sent")) and bool(prior_episode),
        "alert_episode_key": prior_episode, "error_message": None,
    }
    outcome = {"state": state, "alerted": False, "delivery_error": False}
    delivery_record = {"region": site.region, "site_key": site.site_key, "scheduled_time": None}
    if state in ALERT_STATES:
        # Repeated failures of the same kind are one episode, so a delta feed that
        # uploads every few minutes does not send an alert for every upload.
        episode_key = (prior_episode if prior_state == state and prior_episode else
                       _digest([site.region, site.site_key, "delta", state, checked_at.isoformat()]))
        record["alert_episode_key"] = episode_key
        if store.get_delivery(episode_key):
            # Every channel already received this episode's alert.
            record["alert_sent"] = True
            store.upsert_delta_run(record)
            return outcome
        subject, body = delta_alert_text(site, result, status_url, checked_at)
        try:
            sent = _deliver(store, notifiers, key=episode_key,
                            record={**delivery_record, "kind": "delta_alert"}, subject=subject, body=body,
                            details={"site_key": site.site_key, "region": site.region,
                                     "version": site.version, "app": site.app,
                                     "state": f"delta {state}",
                                     "scheduled_time": format_ist(result["scheduled_time"]),
                                     "checked_at": format_ist(checked_at),
                                     "api_timestamp": format_epoch_ms_ist(entry.get("timeStamp")),
                                     "expected_cause": ("No delta upload after the expected delta run"
                                                        if state == "missing" else "—"),
                                     "status_url": status_url,
                                     "_email_recipients": ", ".join(email_recipients)},
                            dry_run=cfg.dry_run)
        except Exception as exc:
            outcome["delivery_error"] = True
            sent = bool(getattr(exc, "delivered", False))
            record["error_message"] = f"delta alert delivery failed: {exc}"
            LOGGER.exception("delta alert delivery failed for %s [%s]", site.site_key, site.region)
        outcome["alerted"] = sent
        record["alert_sent"] = bool(sent or store.get_delivery(episode_key))
    elif state == "ok" and prior_episode:
        recovery_key = _digest([prior_episode, "recovered"])
        code_text = f" · {entry['code']}" if entry.get("code") is not None else ""
        body = (f"Delta indexing previously showed {prior_state or 'a failure'} and the latest delta upload has succeeded.\n"
                f"Latest delta status: {entry.get('status', 'success')}"
                f"{code_text}.\n"
                f"Status URL: {status_url}")
        try:
            sent = _deliver(store, notifiers, key=recovery_key,
                            record={**delivery_record, "kind": "delta_recovered"},
                            subject=f"Delta indexing alert: recovered - {site.site_key} [{site.region}]",
                            body=body,
                            details={"site_key": site.site_key, "region": site.region,
                                     "version": site.version, "app": site.app, "state": "delta recovered",
                                     "scheduled_time": format_ist(result["scheduled_time"]),
                                     "checked_at": format_ist(checked_at),
                                     "api_timestamp": format_epoch_ms_ist(entry.get("timeStamp")),
                                     "expected_cause": "—", "status_url": status_url,
                                     "_email_recipients": ", ".join(email_recipients)},
                            dry_run=cfg.dry_run)
        except Exception as exc:
            outcome["delivery_error"] = True
            sent = bool(getattr(exc, "delivered", False))
            record["error_message"] = f"delta recovery delivery failed: {exc}"
            LOGGER.exception("delta recovery delivery failed for %s [%s]", site.site_key, site.region)
        # Keep the episode until recovery is confirmed so a failed send retries next poll.
        if sent or store.get_delivery(recovery_key):
            record["alert_episode_key"], record["alert_sent"] = None, True
            outcome["alerted"] = bool(sent)
    elif state == "ok":
        record["alert_sent"] = False
    store.upsert_delta_run(record)
    LOGGER.info("site=%s region=%s feed=delta state=%s alert_sent=%s",
                site.site_key, site.region, state, record["alert_sent"])
    return outcome


def run_checks(cfg: Config, *, now: datetime | None = None, group: str = "all") -> dict[str, Any]:
    """Fetch, evaluate and persist the previous and latest run per site."""
    checked_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not cfg.supabase_url or not cfg.supabase_service_role_key:
        raise ValueError("Supabase persistence is required (set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)")
    store = SupabaseStore(cfg.supabase_url, cfg.supabase_service_role_key, cfg.request_timeout)
    store.prune((checked_at - timedelta(days=7)).isoformat())
    csv_path = cfg.site_csv_path
    try:
        content = _loader(cfg).load(csv_path)
    except Exception:
        LOGGER.exception("could not load configured site source")
        sites, config_errors = [], ["could not load configured site source"]
    else:
        sites, config_errors = parse_sites(content, cfg.region_hosts)
    sites, managed_errors = merge_site_configs(sites, store.site_configs(), cfg.region_hosts)
    group_settings = {row["group_key"]: row for row in store.notification_groups()}
    config_errors.extend(managed_errors)
    if group == "commerce":
        sites = [site for site in sites if site.app in {"shopify", "bigcommerce"}]
    elif group == "enrichment":
        sites = [site for site in sites if site.app == "enrichment"]
    counts: dict[str, Any] = {"sites": len(sites), "delta_sites": sum(1 for site in sites if site.delta),
                              "ok": 0, "pending": 0,
                              "alerted": 0, "checker_errors": 0,
                              "config_errors": len(config_errors), "delivery_errors": 0}

    for error in config_errors:
        LOGGER.error("config_error %s", error)
    if config_errors:
        fingerprint = _digest(sorted(config_errors))
        key = _digest(["config_error", fingerprint])
        _deliver(store, _notifiers(cfg), key=key,
                 record={"kind": "config_error", "region": "all", "site_key": "", "scheduled_time": None},
                 subject="Indexing alert: config_error",
                 body="Invalid site CSV rows:\n" + "\n".join(config_errors), dry_run=cfg.dry_run)

    client = StatusClient(cfg.request_timeout)

    results: list[tuple[Any, list[dict[str, Any]] | Exception]] = []
    delta_results: list[tuple[Any, list[dict[str, Any]] | Exception]] = []
    with ThreadPoolExecutor(max_workers=cfg.max_workers) as pool:
        futures = {pool.submit(client.fetch, cfg.region_hosts[site.region], site.site_key): (site, results)
                   for site in sites}
        futures.update({pool.submit(client.fetch, cfg.region_hosts[site.region], site.site_key, "delta"):
                        (site, delta_results) for site in sites if site.delta})
        for future in as_completed(futures):
            site, bucket_list = futures[future]
            try:
                bucket_list.append((site, future.result()))
            except Exception as exc:
                bucket_list.append((site, exc))

    # Each entry is (site, error, feed) where feed is "full" or "delta".
    checker_errors: dict[str, list[tuple[Any, Exception, str]]] = {}
    for site, result_or_error in delta_results:
        recipients = group_settings.get("enrichment" if site.app == "enrichment" else "commerce",
                                        {}).get("email_recipients", [])
        if isinstance(result_or_error, Exception):
            counts["checker_errors"] += 1
            checker_errors.setdefault(site.region, []).append((site, result_or_error, "delta"))
            prior = store.get_delta_run(site.region, site.site_key) or {}
            store.upsert_delta_run({
                "region": site.region, "site_key": site.site_key, "version": site.version, "app": site.app,
                "checked_at": checked_at.isoformat(), "state": "checker_error",
                "status_url": build_status_url(cfg.region_hosts[site.region], site.site_key, "delta"),
                "latest_entry": None,
                "alert_sent": bool(prior.get("alert_sent")) and bool(prior.get("alert_episode_key")),
                "alert_episode_key": prior.get("alert_episode_key"), "error_message": str(result_or_error),
            })
            LOGGER.error("site=%s region=%s feed=delta state=checker_error error=%s",
                         site.site_key, site.region, result_or_error)
            continue
        outcome = _check_delta(store, _group_notifiers(cfg, group_settings, site.app), cfg, site,
                               result_or_error, checked_at, recipients)
        counts["alerted"] += int(outcome["alerted"])
        counts["delivery_errors"] += int(outcome["delivery_error"])

    for site, result_or_error in results:
        notifiers = _group_notifiers(cfg, group_settings, site.app)
        if isinstance(result_or_error, Exception):
            counts["checker_errors"] += 1
            checker_errors.setdefault(site.region, []).append((site, result_or_error, "full"))
            _, latest, _ = schedule_times(site, checked_at)
            store.upsert_run({
                "region": site.region, "site_key": site.site_key,
                "version": site.version, "app": site.app,
                "scheduled_time": latest.isoformat(), "checked_at": checked_at.isoformat(),
                "state": "checker_error", "status_url": f"https://{cfg.region_hosts[site.region]}/api/{site.site_key}/catalog/status",
                "latest_entry": None, "alert_sent": False, "alert_episode_key": None,
                "error_message": str(result_or_error),
            })
            LOGGER.error("site=%s region=%s state=checker_error error=%s", site.site_key, site.region, result_or_error)
            continue

        history = result_or_error
        status_url = f"https://{cfg.region_hosts[site.region]}/api/{site.site_key}/catalog/status"
        scheduled_windows = open_schedule_windows(site, checked_at, cfg.buffer_minutes)
        evaluated = [evaluate(site, history, checked_at, scheduled, boundary,
                              cfg.buffer_minutes, cfg.timestamp_semantics)
                     for scheduled, boundary in scheduled_windows]
        for window_index, ((scheduled, boundary), result) in enumerate(zip(scheduled_windows, evaluated)):
            state = result["state"]
            entry = result.get("latest_entry") or {}
            scheduled_iso = scheduled.isoformat()
            scheduled_ist = format_ist(scheduled)
            prior_run = store.get_run(site.region, site.site_key, scheduled_iso)
            prior_state = prior_run.get("state") if prior_run else None
            prior_episode = prior_run.get("alert_episode_key") if prior_run else None
            delivery_record = {
                "region": site.region, "site_key": site.site_key,
                "scheduled_time": scheduled_iso, "kind": "alert",
            }
            run_record = {
                "region": site.region, "site_key": site.site_key,
                "version": site.version, "app": site.app,
                "scheduled_time": scheduled_iso, "checked_at": checked_at.isoformat(),
                "state": state, "status_url": status_url,
                "latest_entry": entry if entry else None,
                "alert_sent": False, "alert_episode_key": None, "error_message": None,
                "recovered_by_scheduled_time": None,
            }
            sent = False
            if state in ALERT_STATES:
                if prior_state == state and prior_episode:
                    episode_key = prior_episode
                else:
                    episode_key = _digest([site.region, site.site_key, scheduled_iso,
                                           state, checked_at.isoformat()])
                run_record["alert_episode_key"] = episode_key
                recovery_key = _digest([episode_key, "recovered"])
                already_recovered = bool(store.get_delivery(recovery_key))
                later_success = next(
                    ((scheduled_windows[later][0], evaluated[later].get("latest_entry") or {})
                     for later in range(window_index + 1, len(evaluated))
                     if evaluated[later].get("state") == "ok"),
                    None)
                if already_recovered:
                    run_record["alert_sent"] = True
                    run_record["recovered_by_scheduled_time"] = (
                        prior_run.get("recovered_by_scheduled_time") if prior_run else None)
                elif later_success:
                    recovered_scheduled, recovered_entry = later_success
                    run_record["recovered_by_scheduled_time"] = recovered_scheduled.isoformat()
                    try:
                        sent = _send_recovery(
                            store, notifiers, site=site, incident_state=state,
                            incident_scheduled=scheduled, recovered_scheduled=recovered_scheduled,
                            latest_entry=recovered_entry,
                            checked_at=checked_at, episode_key=episode_key,
                            status_url=status_url, dry_run=cfg.dry_run,
                            email_recipients=group_settings.get("enrichment" if site.app == "enrichment" else "commerce", {}).get("email_recipients", []))
                    except Exception as exc:
                        counts["delivery_errors"] += 1
                        sent = bool(getattr(exc, "delivered", False))
                        run_record["error_message"] = f"recovery delivery failed: {exc}"
                        LOGGER.exception("recovery delivery failed for %s [%s]", site.site_key, site.region)
                    run_record["alert_sent"] = bool(sent or store.get_delivery(recovery_key))
                    if run_record["alert_sent"]:
                        counts["alerted"] += 1
                else:
                    subject, body = alert_text(site, result, cfg.region_hosts[site.region], checked_at)
                    try:
                        api_timestamp_ist = format_epoch_ms_ist(entry["timeStamp"])
                    except (KeyError, TypeError, OverflowError, OSError):
                        api_timestamp_ist = "none"
                    try:
                        sent = _deliver(store, notifiers, key=episode_key, record=delivery_record,
                                        subject=subject, body=body,
                                        details={"site_key": site.site_key, "region": site.region,
                                                 "version": site.version, "app": site.app,
                                                 "state": state, "scheduled_time": scheduled_ist,
                                                 "checked_at": format_ist(checked_at),
                                                 "api_timestamp": api_timestamp_ist,
                                                 "expected_cause": expected_cause(state),
                                                 "status_url": status_url}, dry_run=cfg.dry_run)
                    except Exception as exc:
                        counts["delivery_errors"] += 1
                        sent = bool(getattr(exc, "delivered", False))
                        run_record["error_message"] = f"alert delivery failed: {exc}"
                        LOGGER.exception("alert delivery failed for %s [%s]", site.site_key, site.region)
                    if sent:
                        counts["alerted"] += 1
                    run_record["alert_sent"] = bool(sent or store.get_delivery(episode_key))
            elif state == "ok":
                # Keep the episode key until its recovery message is confirmed;
                # failed recovery delivery will then retry on the next poll.
                recovery_episode = prior_episode if prior_state in ALERT_STATES else None
                if prior_state == "ok":
                    recovery_episode = prior_episode
                if recovery_episode:
                    recovery_key = _digest([recovery_episode, "recovered"])
                    run_record["alert_episode_key"] = recovery_episode
                    try:
                        recovery_sent = _send_recovery(
                            store, notifiers, site=site,
                            incident_state=prior_state or "failure",
                            incident_scheduled=scheduled, recovered_scheduled=scheduled,
                            latest_entry=entry, checked_at=checked_at,
                            episode_key=recovery_episode, status_url=status_url,
                            dry_run=cfg.dry_run,
                            email_recipients=group_settings.get("enrichment" if site.app == "enrichment" else "commerce", {}).get("email_recipients", []))
                        if recovery_sent or store.get_delivery(recovery_key):
                            run_record["alert_episode_key"] = None
                            run_record["recovered_by_scheduled_time"] = scheduled.isoformat()
                            run_record["alert_sent"] = True
                    except Exception as exc:
                        counts["delivery_errors"] += 1
                        run_record["error_message"] = f"recovery delivery failed: {exc}"
                        LOGGER.exception("recovery delivery failed for %s [%s]", site.site_key, site.region)
            if state == "pending":
                counts["pending"] += 1
            elif state == "ok":
                counts["ok"] += 1
            store.upsert_run(run_record)
            LOGGER.info("site=%s region=%s scheduled_time=%s state=%s alert_sent=%s",
                        site.site_key, site.region, scheduled.isoformat(), state, run_record["alert_sent"])

    # One checker_error notification per region and half-hour check bucket.
    bucket = checked_at.replace(minute=(checked_at.minute // 30) * 30, second=0, microsecond=0).isoformat()
    for region, errors in checker_errors.items():
      grouped_errors: dict[str, list[tuple[Any, Exception, str]]] = {}
      for site_error in errors:
          grouped_errors.setdefault("enrichment" if site_error[0].app == "enrichment" else "commerce", []).append(site_error)
      for alert_group, group_errors in grouped_errors.items():
        key = _digest([region, "checker_error", alert_group, bucket])
        body = "Status API checks failed after retries; these are checker errors, not indexing failures:\n"
        body += "\n".join(f"{site.site_key}{' (delta)' if feed == 'delta' else ''}: {error}"
                           for site, error, feed in group_errors)
        try:
            error_notifiers = _group_notifiers(cfg, group_settings, group_errors[0][0].app)
            sent = _deliver(store, error_notifiers, key=key,
                            record={"kind": "checker_error", "region": region, "site_key": "", "scheduled_time": bucket},
                            subject=f"Indexing alert: checker_error [{alert_group} · {region}]", body=body,
                            details={"region": region, "state": "checker_error", "scheduled_time": bucket})
            if sent:
                counts["alerted"] += 1
                for site, error, feed in group_errors:
                    if feed != "full":
                        continue
                    _, latest, _ = schedule_times(site, checked_at)
                    store.upsert_run({
                        "region": site.region, "site_key": site.site_key,
                        "version": site.version, "app": site.app,
                        "scheduled_time": latest.isoformat(), "checked_at": checked_at.isoformat(),
                        "state": "checker_error",
                        "status_url": f"https://{cfg.region_hosts[site.region]}/api/{site.site_key}/catalog/status",
                        "latest_entry": None, "alert_sent": True, "alert_episode_key": None,
                        "error_message": str(error),
                    })
        except Exception:
            counts["delivery_errors"] += 1
            LOGGER.exception("checker-error summary delivery failed for region %s", region)

    return {"checked_at": checked_at.isoformat(), "counts": counts}
