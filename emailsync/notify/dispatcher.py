"""Durable notification queue, retry loop, digests, and job-finished snapshots."""

import logging
import re
import threading
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import httpx

from emailsync.notify.channels import send_notification
from emailsync.notify.events import decide
from emailsync.notify.settings import (
    NotificationSettings,
    load_notification_settings,
    save_digest_marker,
)
from emailsync.options import Options

BACKOFF_SECONDS = (30, 120, 600, 3600, 21600)
logger = logging.getLogger(__name__)


def _timestamp(value):
    if value is None:
        return None
    return datetime.fromtimestamp(value).astimezone().isoformat()


def _job_url(base_url, job_id):
    base_url = base_url.strip()
    if not base_url:
        return None
    try:
        parsed = urlsplit(base_url)
        if parsed.hostname:
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            netloc = f"{host}:{parsed.port}" if parsed.port else host
            base_url = urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
        else:
            base_url = base_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    except ValueError:
        base_url = base_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return f"{base_url.rstrip('/')}/jobs/{job_id}"


def _latest_digest_slot(now: datetime, frequency: str, digest_time: str, weekday: int) -> datetime:
    hour, minute = (int(part) for part in digest_time.split(":", 1))
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if frequency == "weekly":
        slot -= timedelta(days=(slot.weekday() - int(weekday)) % 7)
    if slot > now:
        slot -= timedelta(days=7 if frequency == "weekly" else 1)
    return slot


def _task_counts(store, job_id):
    return {
        task["kind"]: {name: int(task.get(name) or 0) for name in ("copied", "updated", "skipped", "failed")}
        for task in store.get_tasks(job_id)
    }


def _status_title(event):
    return {
        "failed": "Failed",
        "completed_with_errors": "Completed with errors",
        "review": "Needs review",
        "recovered": "Recovered",
        "completed": "Completed",
        "digest": "Summary",
        "test": "Test notification",
    }.get(event, event.replace("_", " ").title())


def _redact_error(value):
    if not value:
        return None
    error = str(value)
    error = re.sub(
        r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@",
        r"\1***@",
        error,
    )
    error = re.sub(r"(?i)\b(password|token|secret)\s*=\s*[^\s&;,]+", r"\1=***", error)
    error = re.sub(r"(?i)\bAuthorization\s*:\s*[^\r\n]+", "Authorization: ***", error)
    error = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer ***", error)
    return error[:500]


def _payload(job, event, settings, store):
    job_id = job["id"]
    name = job["name"]
    status = job["status"]
    title = f"{name}: {_status_title(event)}"
    finished_at = job.get("finished_at")
    started_at = job.get("started_at")
    duration = max(0, int(finished_at - started_at)) if finished_at and started_at else 0
    url = _job_url(settings.base_url, job_id)
    error = _redact_error(job.get("last_error"))
    counts = _task_counts(store, job_id)
    details = [f"Migration: {name}", f"Status: {_status_title(event)}"]
    for kind, values in counts.items():
        details.append(
            f"{kind.title()}: {values['copied']} copied, {values['updated']} updated, "
            f"{values['skipped']} skipped, {values['failed']} failed"
        )
    if error:
        details.append(error)
    if url:
        details.append(url)
    return {
        "event": event,
        "title": title,
        "text": "\n".join(details),
        "job": {
            "id": job_id,
            "name": name,
            "status": status,
            "url": url,
            "started_at": _timestamp(started_at),
            "finished_at": _timestamp(finished_at),
            "duration_s": duration,
            "dry_run": bool((job.get("config") or {}).get("options", {}).get("dry_run")),
            "counts": counts,
            "error": error,
        },
    }


def _delivery_error(channel, exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{channel} delivery returned HTTP {exc.response.status_code}"
    return f"{channel} delivery failed ({type(exc).__name__})"


class NotificationDispatcher:
    def __init__(self, store, secretbox, sender=send_notification, settings_loader=None):
        self.store = store
        self.secretbox = secretbox
        self.sender = sender
        self.settings_loader = settings_loader or (
            lambda: load_notification_settings(self.store, self.secretbox)
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="notification-dispatcher")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=30)

    def wake(self):
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                logger.exception("Notification dispatcher cycle failed")
            self._wake.wait(15)
            self._wake.clear()

    def run_once(self, now: float | None = None):
        local_now = datetime.now().astimezone() if now is None else datetime.fromtimestamp(now).astimezone()
        now = local_now.timestamp()
        settings = self.settings_loader()
        self._maybe_enqueue_digest(settings, now, local_now)
        enabled_channels = set(settings.enabled_channels())
        for row in self.store.due_notifications(now):
            if row["channel"] not in enabled_channels:
                self.store.fail_notification(
                    row["id"],
                    "channel disabled",
                    BACKOFF_SECONDS,
                    now,
                    terminal=True,
                )
                continue
            try:
                self.sender(settings, row["channel"], row["payload"])
            except Exception as exc:
                self._record_failure(row, _delivery_error(row["channel"], exc), now)
            else:
                self.store.mark_notification_sent(row["id"], now)

    def _record_failure(self, row, error, now):
        result = self.store.fail_notification(row["id"], error, BACKOFF_SECONDS, now)
        if result and result["terminal"] and result["job_id"] is not None:
            try:
                self.store.add_event(
                    result["job_id"],
                    "error",
                    f"{row['channel']} notification delivery failed after {result['attempts']} attempts",
                )
            except Exception:
                logger.exception("Could not log terminal notification failure for job %s", result["job_id"])

    def _maybe_enqueue_digest(self, settings: NotificationSettings, now: float, local_now: datetime):
        if settings.digest not in ("daily", "weekly"):
            return
        if settings.last_digest_at is None:
            settings.last_digest_at = now
            save_digest_marker(self.store, now)
            return
        slot = _latest_digest_slot(local_now, settings.digest, settings.digest_time, settings.digest_weekday)
        if slot.timestamp() > now or slot.timestamp() <= settings.last_digest_at:
            return
        payload = self._digest_payload(settings, settings.last_digest_at, now)
        for channel in settings.enabled_channels():
            self.store.enqueue_notification("digest", None, channel, "digest", payload, now)
        settings.last_digest_at = now
        save_digest_marker(self.store, now)

    def _digest_payload(self, settings, period_start, period_end):
        jobs = []
        ok = failed = needs_review = 0
        for job in self.store.list_jobs():
            options = Options.from_dict((job.get("config") or {}).get("options"))
            if not options.notify:
                continue
            pending = self.store.get_pending_deletions(job["id"])
            in_review = job["status"] == "paused" and bool(pending)
            if in_review:
                needs_review += 1
            elif job["status"] in ("failed", "completed_with_errors"):
                failed += 1
            elif job["status"] == "completed":
                ok += 1
            counts = _task_counts(self.store, job["id"])
            url = _job_url(settings.base_url, job["id"])
            jobs.append(
                {
                    "id": job["id"],
                    "name": job["name"],
                    "status": "review" if in_review else job["status"],
                    "last_finished_at": _timestamp(job.get("finished_at")),
                    "next_run_at": _timestamp(job.get("next_run_at")),
                    "last_error": _redact_error(job.get("last_error")),
                    "counts": counts,
                    "url": url,
                }
            )
        cadence = "Daily" if settings.digest == "daily" else "Weekly"
        title = f"{cadence} summary: {ok} OK, {failed} failed, {needs_review} needs review"
        lines = [title]
        lines.extend(f"{job['name']}: {job['status']}" for job in jobs)
        return {
            "event": "digest",
            "title": title,
            "text": "\n".join(lines),
            "period_start": _timestamp(period_start),
            "period_end": _timestamp(period_end),
            "jobs": jobs,
        }


class NotificationService:
    def __init__(self, store, secretbox, sender=send_notification):
        self.store = store
        self.secretbox = secretbox
        self.dispatcher = NotificationDispatcher(store, secretbox, sender=sender)

    def start(self):
        self.dispatcher.start()

    def stop(self):
        self.dispatcher.stop()

    def job_finished(self, job_id: int, *, status: str | None = None, **_unused):
        job = self.store.get_job(job_id)
        if not job:
            return
        status = status or job["status"]
        if status == "cancelled":
            return
        pending = self.store.get_pending_deletions(job_id)
        in_review = status == "paused" and bool(pending)
        if status == "paused" and not in_review:
            return

        config = job.get("config") or {}
        options = Options.from_dict(config.get("options"))
        state = self.store.get_job_notify_state(job_id)
        settings = self.dispatcher.settings_loader() if options.notify else None
        event = (
            decide(state, status, in_review, options.sync_interval_minutes > 0, settings)
            if settings
            else None
        )
        channels = settings.enabled_channels() if event else []
        channel_payloads = {}
        if event and channels:
            payload = _payload(job, event, settings, self.store)
            channel_payloads = {channel: payload for channel in channels}

        last_status = "review" if in_review else status
        success_notified = state["success_notified"] or bool(status == "completed" and event and channels)
        self.store.record_job_notification(
            job_id,
            last_status,
            success_notified,
            kind="event" if channel_payloads else None,
            channel_payloads=channel_payloads,
            event=event if channel_payloads else None,
        )
        if channel_payloads:
            self.dispatcher.wake()

    def send_test(self, channel: str) -> str:
        settings = self.dispatcher.settings_loader()
        if channel == "email":
            configured = bool(settings.smtp_host and settings.email_from and settings.email_to)
        elif channel == "webhook":
            configured = bool(settings.webhook_url)
        else:
            configured = False
        if not configured:
            raise ValueError(f"{channel.capitalize()} notifications are not fully configured.")
        payload = {
            "event": "test",
            "title": "Email Sync test notification",
            "text": "This is a test notification from Email Sync.",
            "job": None,
        }
        notification_id = self.store.enqueue_test_notification(channel, "test", payload)
        try:
            self.dispatcher.sender(settings, channel, payload)
        except Exception as exc:
            error = _delivery_error(channel, exc)
            self.store.finish_test_notification(notification_id, error)
            raise ValueError(error) from exc
        self.store.finish_test_notification(notification_id)
        return "Test notification sent."
