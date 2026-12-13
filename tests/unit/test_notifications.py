import json
import os
import time
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.jobs.control import TaskResult
from emailsync.jobs.manager import JobManager
from emailsync.notify import channels
from emailsync.notify.dispatcher import (
    BACKOFF_SECONDS,
    NotificationDispatcher,
    _digest_slot_key,
    _latest_digest_slot,
    _payload,
)
from emailsync.notify.events import decide
from emailsync.notify.settings import (
    ENV_FIELDS,
    NotificationSettings,
    load_notification_settings,
    save_notification_settings,
)
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import create_app


def _store(tmp_path):
    settings = Settings(tmp_path, "notification-test-key", 2, False, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    return settings, store, secretbox


def _clear_notification_env(monkeypatch):
    for variable in ENV_FIELDS.values():
        monkeypatch.delenv(variable, raising=False)


def _job_config(*, notify=True, interval=0):
    return JobConfig(
        "Notification test",
        {
            "mail": {
                "source": Endpoint("gmail", host="imap.example.test", username="alice"),
                "dest": Endpoint("jmap", url="https://jmap.example.test", username="alice"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(notify=notify, sync_interval_minutes=interval),
    )


def test_decide_failure_streak_recovery_and_success_modes():
    settings = NotificationSettings()
    state = {"last_status": None, "success_notified": False}
    assert decide(state, "failed", False, True, settings) == "failed"
    state["last_status"] = "failed"
    assert decide(state, "failed", False, True, settings) is None
    assert decide(state, "completed", False, True, settings) == "recovered"

    settings.on_success = "off"
    assert (
        decide({"last_status": None, "success_notified": False}, "completed", False, False, settings) is None
    )
    settings.on_success = "every"
    assert (
        decide({"last_status": None, "success_notified": True}, "completed", False, True, settings)
        == "completed"
    )
    settings.on_success = "milestones"
    assert (
        decide({"last_status": None, "success_notified": False}, "completed", False, True, settings)
        == "completed"
    )
    assert decide({"last_status": None, "success_notified": True}, "completed", False, True, settings) is None
    assert (
        decide({"last_status": None, "success_notified": True}, "completed", False, False, settings)
        == "completed"
    )


def test_decide_review_pause_cancel_and_errors():
    settings = NotificationSettings()
    state = {"last_status": None, "success_notified": False}
    assert decide(state, "paused", True, False, settings) == "review"
    assert decide(state, "paused", False, False, settings) is None
    assert decide(state, "cancelled", True, False, settings) is None
    assert decide(state, "completed_with_errors", False, False, settings) == "completed_with_errors"
    settings.on_review = False
    settings.on_errors = False
    assert decide(state, "paused", True, False, settings) is None
    assert decide(state, "completed_with_errors", False, False, settings) is None


def test_notification_settings_encrypt_secrets_and_apply_env_overrides(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    settings = NotificationSettings(
        smtp_host="saved.smtp",
        smtp_password="smtp-secret",
        webhook_url="https://saved.example.test/hook",
        webhook_header_value="header-secret",
    )
    save_notification_settings(store, secretbox, settings)
    stored = store.get_setting("notifications")
    assert "smtp-secret" not in stored
    assert "header-secret" not in stored
    assert "https://saved.example.test/hook" not in stored
    assert "secrets_enc" in json.loads(stored)
    loaded = load_notification_settings(store, secretbox, environ={})
    assert loaded.smtp_password == "smtp-secret"
    assert loaded.webhook_header_value == "header-secret"
    assert loaded.webhook_url == "https://saved.example.test/hook"

    legacy = json.loads(stored)
    legacy["webhook_url"] = "https://legacy.example.test/hook"
    old_secrets = secretbox.decrypt(legacy["secrets_enc"])
    old_secrets.pop("webhook_url")
    legacy["secrets_enc"] = secretbox.encrypt(old_secrets)
    store.set_setting("notifications", json.dumps(legacy))
    assert (
        load_notification_settings(store, secretbox, environ={}).webhook_url
        == "https://legacy.example.test/hook"
    )

    overridden = load_notification_settings(
        store,
        secretbox,
        environ={
            "EMAIL_SYNC_SMTP_HOST": "env.smtp",
            "EMAIL_SYNC_SMTP_PORT": "2525",
            "EMAIL_SYNC_WEBHOOK_URL": "https://env.example.test/hook",
        },
    )
    assert overridden.smtp_host == "env.smtp"
    assert overridden.smtp_port == 2525
    assert overridden.webhook_url == "https://env.example.test/hook"
    assert overridden.email_enabled is True
    assert overridden.webhook_enabled is True
    assert overridden.env_overrides == {"smtp_host", "smtp_port", "webhook_url"}


def test_digest_slots_and_first_enable_does_not_send(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    daily_time = datetime(2025, 1, 8, 9, 0)
    assert _latest_digest_slot(daily_time, "daily", "08:00", 0).hour == 8
    weekly = _latest_digest_slot(daily_time, "weekly", "08:00", 0)
    assert weekly.weekday() == 0
    assert weekly.hour == 8
    assert _digest_slot_key(weekly, "weekly") == "weekly:2025-W02"

    notification_settings = NotificationSettings(
        digest="daily",
        webhook_enabled=True,
        webhook_url="https://hook.example.test",
        last_digest_at=None,
    )
    save_notification_settings(store, secretbox, notification_settings)
    dispatcher = NotificationDispatcher(store, secretbox, sender=lambda *_args: None)
    dispatcher.run_once(daily_time.timestamp())
    assert store.list_notifications() == []
    saved = load_notification_settings(store, secretbox, environ={})
    assert saved.last_digest_at == pytest.approx(daily_time.timestamp())
    assert saved.last_digest_slot == f"daily:{daily_time.date().isoformat()}"

    included_id = store.create_job("Included", asdict(_job_config()), None)
    error_id = store.create_job("Errored", asdict(_job_config()), None)
    excluded_id = store.create_job("Excluded", asdict(_job_config(notify=False)), None)
    store.update_job(included_id, status="completed", finished_at=daily_time.timestamp())
    store.update_job(error_id, status="failed", last_error="token=private https://u:p@example.test")
    store.update_job(excluded_id, status="failed")
    store.reset_task(included_id, "mail", "completed")
    store.update_task(included_id, "mail", copied=2)
    store.reset_task(included_id, "contacts", "completed")
    store.update_task(included_id, "contacts", copied=99)
    notification_settings.last_digest_at = datetime(2025, 1, 7, 9, 0).timestamp()
    notification_settings.last_digest_slot = "daily:2025-01-07"
    save_notification_settings(store, secretbox, notification_settings)
    dispatcher.run_once(datetime(2025, 1, 8, 9, 1).timestamp())
    rows = store.list_notifications()
    assert len(rows) == 1
    assert rows[0]["kind"] == "digest"
    assert rows[0]["payload"]["event"] == "digest"
    assert {job["id"] for job in rows[0]["payload"]["jobs"]} == {included_id, error_id}
    assert rows[0]["payload"]["title"] == "Daily summary: 1 OK, 1 failed, 0 needs review"
    included_job = next(job for job in rows[0]["payload"]["jobs"] if job["id"] == included_id)
    assert included_job["last_finished_at"]
    assert included_job["counts"] == {"mail": {"copied": 2, "updated": 0, "skipped": 0, "failed": 0}}
    error_job = next(job for job in rows[0]["payload"]["jobs"] if job["id"] == error_id)
    assert error_job["last_error"] == "token=*** https://***@example.test"


def test_daily_digest_slot_identity_is_stable_across_fall_back(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    original_timezone = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        zone = ZoneInfo("America/New_York")
        first_fold = datetime(2025, 11, 2, 1, 45, tzinfo=zone, fold=0)
        second_fold = datetime(2025, 11, 2, 1, 45, tzinfo=zone, fold=1)
        first_timestamp = first_fold.timestamp()
        second_timestamp = second_fold.timestamp()
        local_first = datetime.fromtimestamp(first_timestamp)
        slot = _latest_digest_slot(local_first, "daily", "01:30", 0)
        assert slot.tzinfo is None
        assert _digest_slot_key(slot, "daily") == "daily:2025-11-02"

        save_notification_settings(
            store,
            secretbox,
            NotificationSettings(
                digest="daily",
                webhook_enabled=True,
                webhook_url="https://hook.example.test",
                digest_time="01:30",
                last_digest_at=time.mktime(datetime(2025, 11, 1, 0, 0).timetuple()),
                last_digest_slot="daily:2025-11-01",
            ),
        )
        dispatcher = NotificationDispatcher(store, secretbox, sender=lambda *_args: None)
        dispatcher.run_once(first_timestamp)
        dispatcher.run_once(second_timestamp)
        dispatcher.run_once(second_timestamp + 60)
        rows = store.list_notifications()
        assert len(rows) == 1
        assert rows[0]["kind"] == "digest"
        saved = load_notification_settings(store, secretbox, environ={})
        assert saved.last_digest_slot == "daily:2025-11-02"
    finally:
        if original_timezone is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_timezone)
        time.tzset()


def test_digest_does_not_replay_an_older_slot_after_time_moves_back(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    now = datetime(2025, 1, 8, 9, 0)
    now_timestamp = now.timestamp()
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            digest="daily",
            webhook_enabled=True,
            webhook_url="https://hook.example.test",
            last_digest_at=now_timestamp - 86400,
            last_digest_slot="daily:2025-01-09",
        ),
    )
    dispatcher = NotificationDispatcher(store, secretbox, sender=lambda *_args: None)
    dispatcher.run_once(now_timestamp)
    assert store.list_notifications() == []
    saved = load_notification_settings(store, secretbox, environ={})
    assert saved.last_digest_slot == "daily:2025-01-09"


@pytest.mark.parametrize(
    ("frequency", "stored_slot", "expected_slot"),
    [
        ("daily", "weekly:2025-W02", "daily:2025-01-08"),
        ("weekly", "daily:2025-01-07", "weekly:2025-W02"),
        ("daily", "2025-01-07", "daily:2025-01-08"),
    ],
    ids=("weekly-to-daily", "daily-to-weekly", "legacy-unprefixed"),
)
def test_digest_frequency_switch_or_legacy_marker_reseeds_without_sending(
    tmp_path, monkeypatch, frequency, stored_slot, expected_slot
):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    now = datetime(2025, 1, 8, 9, 0)
    now_timestamp = now.timestamp()
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            digest=frequency,
            webhook_enabled=True,
            webhook_url="https://hook.example.test",
            last_digest_at=now_timestamp - 86400,
            last_digest_slot=stored_slot,
        ),
    )
    dispatcher = NotificationDispatcher(store, secretbox, sender=lambda *_args: None)
    dispatcher.run_once(now_timestamp)

    assert store.list_notifications() == []
    saved = load_notification_settings(store, secretbox, environ={})
    assert saved.last_digest_at == pytest.approx(now_timestamp)
    assert saved.last_digest_slot == expected_slot


def test_dispatcher_success_backoff_terminal_failure_and_restart(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(webhook_enabled=True, webhook_url="https://hook.example.test"),
    )
    job_id = store.create_job("Retry job", {"options": {"notify": True}}, None)
    calls = []

    def failing_sender(_settings, channel, payload):
        calls.append((channel, payload["event"]))
        raise RuntimeError("do not persist this error text")

    notification_id = store.enqueue_notification(
        "event", job_id, "webhook", "failed", {"event": "failed"}, now=1000
    )
    dispatcher = NotificationDispatcher(store, secretbox, sender=failing_sender)
    current = 1000
    for attempt in range(1, 7):
        dispatcher.run_once(current)
        row = next(item for item in store.list_notifications() if item["id"] == notification_id)
        assert row["attempts"] == attempt
        if attempt < 6:
            delay = BACKOFF_SECONDS[attempt - 1]
            assert row["next_attempt_at"] == current + delay
            dispatcher.run_once(current + delay - 1)
            assert len(calls) == attempt
            current += delay
    row = next(item for item in store.list_notifications() if item["id"] == notification_id)
    assert row["status"] == "failed"
    assert row["attempts"] == 6
    assert row["last_error"] == "webhook delivery failed (RuntimeError)"
    assert len(calls) == 6
    events = store.get_events(job_id)
    assert any("failed after 6 attempts" in item["message"] for item in events)

    pending_id = store.enqueue_notification(
        "event", job_id, "webhook", "completed", {"event": "completed"}, now=current + 1
    )
    restarted = NotificationDispatcher(
        store, secretbox, sender=lambda *_args: calls.append(("webhook", "completed"))
    )
    restarted.run_once(current + 1)
    pending = next(item for item in store.list_notifications() if item["id"] == pending_id)
    assert pending["status"] == "sent"
    assert pending["attempts"] == 1
    assert calls[-1] == ("webhook", "completed")


def test_dispatcher_fails_pending_rows_when_channel_is_disabled(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(webhook_enabled=True, webhook_url="https://hook.example.test"),
    )
    notification_id = store.enqueue_notification(
        "event", None, "webhook", "completed", {"event": "completed"}, now=1000
    )
    save_notification_settings(store, secretbox, NotificationSettings())
    calls = []
    dispatcher = NotificationDispatcher(
        store,
        secretbox,
        sender=lambda *_args: calls.append("sent"),
    )

    dispatcher.run_once(1000)
    row = next(item for item in store.list_notifications() if item["id"] == notification_id)
    assert row["status"] == "failed"
    assert row["last_error"] == "channel disabled"
    assert row["attempts"] == 1
    assert calls == []
    dispatcher.run_once(1000 + BACKOFF_SECONDS[-1] + 1)
    assert calls == []
    assert next(item for item in store.list_notifications() if item["id"] == notification_id)["attempts"] == 1


def test_smtp_partial_acceptance_is_sent_and_logged_as_warning(tmp_path, monkeypatch, caplog):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    job_id = store.create_job("Email job", {"options": {"notify": True}}, None)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            email_enabled=True,
            smtp_host="smtp.example.test",
            smtp_security="none",
            email_from="sync@example.test",
            email_to="accepted@example.test, refused@example.test",
        ),
    )

    class FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def sendmail(self, *_args):
            return {"refused@example.test": (550, b"rejected")}

    monkeypatch.setattr(channels.smtplib, "SMTP", FakeSMTP)
    notification_id = store.enqueue_notification(
        "event", job_id, "email", "failed", {"event": "failed", "text": "Failed"}, now=1000
    )
    dispatcher = NotificationDispatcher(store, secretbox, sender=channels.send_notification)
    with caplog.at_level("WARNING", logger="emailsync.notify.dispatcher"):
        dispatcher.run_once(1000)
    row = next(item for item in store.list_notifications() if item["id"] == notification_id)
    assert row["status"] == "sent"
    assert row["attempts"] == 1
    assert "refused@example.test" in row["last_error"]
    assert any("refused@example.test" in event["message"] for event in store.get_events(job_id))
    assert "refused@example.test" in caplog.text


def test_digest_partial_smtp_acceptance_is_recorded_on_sent_row(tmp_path, monkeypatch, caplog):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            email_enabled=True,
            smtp_host="smtp.example.test",
            email_from="sync@example.test",
            email_to="accepted@example.test, refused@example.test",
        ),
    )
    notification_id = store.enqueue_notification(
        "digest", None, "email", "digest", {"event": "digest"}, now=1000
    )
    dispatcher = NotificationDispatcher(
        store,
        secretbox,
        sender=lambda *_args: {"refused@example.test": (550, b"rejected")},
    )
    with caplog.at_level("WARNING", logger="emailsync.notify.dispatcher"):
        dispatcher.run_once(1000)
    row = next(item for item in store.list_notifications() if item["id"] == notification_id)
    assert row["status"] == "sent"
    assert "refused@example.test" in row["last_error"]
    assert "refused@example.test" in caplog.text


def test_send_test_reports_partial_smtp_acceptance_and_records_recipients(tmp_path, monkeypatch, caplog):
    _clear_notification_env(monkeypatch)
    settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            email_enabled=True,
            smtp_host="smtp.example.test",
            email_from="sync@example.test",
            email_to="accepted@example.test, refused@example.test",
        ),
    )
    manager = JobManager(store, secretbox, settings)
    manager.notifier.dispatcher.sender = lambda *_args: {"refused@example.test": (550, b"rejected")}
    with caplog.at_level("WARNING", logger="emailsync.notify.dispatcher"):
        result = manager.notifier.send_test("email")
    assert result == "Sent, but these recipients were refused: refused@example.test"
    row = store.list_notifications()[0]
    assert row["kind"] == "test"
    assert row["status"] == "sent"
    assert "refused@example.test" in row["last_error"]
    assert "refused@example.test" in caplog.text


def test_dispatcher_retention_is_hourly_and_job_deletion_clears_outbox(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    _settings, store, secretbox = _store(tmp_path)
    now = 2_000_000_000
    cutoff = now - 30 * 24 * 60 * 60
    old_sent = store.enqueue_notification("event", None, "webhook", "sent", {}, now=cutoff - 1)
    store.mark_notification_sent(old_sent, cutoff - 1)
    old_failed = store.enqueue_notification("event", None, "webhook", "failed", {}, now=cutoff - 1)
    store.fail_notification(old_failed, "failed", BACKOFF_SECONDS, cutoff - 1, terminal=True)
    old_pending = store.enqueue_notification("event", None, "webhook", "pending", {}, now=cutoff - 1)
    recent_sent = store.enqueue_notification("event", None, "webhook", "sent", {}, now=now - 1)
    store.mark_notification_sent(recent_sent, now - 1)
    dispatcher = NotificationDispatcher(store, secretbox, sender=lambda *_args: None)
    dispatcher.run_once(now)
    rows = {row["id"]: row for row in store.list_notifications()}
    assert old_sent not in rows
    assert old_failed not in rows
    assert old_pending in rows
    assert rows[old_pending]["status"] == "failed"
    assert recent_sent in rows

    late_old_failed = store.enqueue_notification("event", None, "webhook", "failed", {}, now=cutoff - 1)
    store.fail_notification(late_old_failed, "failed", BACKOFF_SECONDS, cutoff - 1, terminal=True)
    dispatcher.run_once(now + 3599)
    assert any(row["id"] == late_old_failed for row in store.list_notifications())
    dispatcher.run_once(now + 3600)
    assert not any(row["id"] == late_old_failed for row in store.list_notifications())

    job_id = store.create_job("Deleted job", {"options": {"notify": True}}, None)
    notification_id = store.enqueue_notification("event", job_id, "webhook", "failed", {}, now=now)
    store.delete_job(job_id)
    assert not any(row["id"] == notification_id for row in store.list_notifications())


def test_webhook_bodies_headers_and_http_status(tmp_path, monkeypatch):
    payload = {
        "event": "failed",
        "title": "Import failed",
        "text": "failed text",
        "job": {"id": 1},
    }
    common = {"webhook_header_name": "X-Secret", "webhook_header_value": "secret"}
    for format_name in ("json", "homeassistant"):
        settings = NotificationSettings(webhook_format=format_name, **common)
        request = channels.webhook_request(settings, payload)
        assert request["json"] == payload
        assert request["headers"]["X-Secret"] == "secret"

    ntfy = channels.webhook_request(NotificationSettings(webhook_format="ntfy", **common), payload)
    assert ntfy["content"] == "failed text"
    assert ntfy["headers"]["Priority"] == "high"
    assert ntfy["headers"]["Title"] == "Import failed"
    assert ntfy["headers"]["X-Secret"] == "secret"
    unicode_ntfy = channels.webhook_request(
        NotificationSettings(webhook_format="ntfy"),
        {"event": "failed", "title": "Équipe", "text": "failed", "tags": "Équipe"},
    )
    encoded_name = "=?UTF-8?B?w4lxdWlwZQ==?="
    assert unicode_ntfy["headers"]["Title"] == encoded_name
    assert unicode_ntfy["headers"]["Tags"] == encoded_name
    assert channels.webhook_request(NotificationSettings(webhook_format="discord"), payload)["json"] == {
        "content": "failed text"
    }
    assert channels.webhook_request(NotificationSettings(webhook_format="slack"), payload)["json"] == {
        "text": "failed text"
    }

    captured = {}

    class Response:
        def raise_for_status(self):
            return None

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response()

    monkeypatch.setattr(channels.httpx, "post", fake_post)
    channels.send_webhook(
        NotificationSettings(webhook_url="https://hook.example.test", webhook_format="discord", **common),
        payload,
    )
    assert captured["timeout"] == 15
    assert captured["json"] == {"content": "failed text"}
    assert captured["headers"]["X-Secret"] == "secret"


def test_email_starttls_login_recipients_and_ssl(tmp_path, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            sent.append(("connect", args, kwargs))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def ehlo(self):
            sent.append(("ehlo",))

        def starttls(self, **kwargs):
            sent.append(("starttls", kwargs))

        def login(self, username, password):
            sent.append(("login", username, password))

        def sendmail(self, sender, recipients, message):
            sent.append(("sendmail", sender, recipients, message))

    monkeypatch.setattr(channels.smtplib, "SMTP", FakeSMTP)
    settings = NotificationSettings(
        smtp_host="smtp.example.test",
        smtp_port=587,
        smtp_security="starttls",
        smtp_username="alice",
        smtp_password="smtp-secret",
        email_from="sync@example.test",
        email_to="first@example.test, second@example.test",
    )
    channels.send_email(
        settings,
        {
            "event": "failed",
            "title": "Import failed",
            "text": "Migration failed",
            "job": {"name": "Migration", "status": "failed"},
        },
    )
    assert any(call[0] == "starttls" for call in sent)
    assert ("login", "alice", "smtp-secret") in sent
    mail_call = next(call for call in sent if call[0] == "sendmail")
    assert mail_call[1] == "sync@example.test"
    assert mail_call[2] == ["first@example.test", "second@example.test"]
    assert "[email-sync] Import failed" in mail_call[3]
    channels.send_email(
        settings,
        {
            "event": "completed",
            "title": "Migration: Dry run completed",
            "text": "Would copy 1 item.",
            "job": {"name": "Migration", "status": "completed", "dry_run": True},
        },
    )
    dry_run_mail = [call for call in sent if call[0] == "sendmail"][-1]
    assert "[email-sync] Migration: Dry run completed" in dry_run_mail[3]

    ssl_calls = []

    class FakeSSL(FakeSMTP):
        def __init__(self, *args, **kwargs):
            ssl_calls.append((args, kwargs))

    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", FakeSSL)
    settings.smtp_security = "ssl"
    settings.smtp_username = ""
    channels.send_email(settings, {"event": "test", "title": "Test", "text": "Test"})
    assert ssl_calls[0][0] == ("smtp.example.test", 587)
    assert ssl_calls[0][1]["timeout"] == 15


def test_manager_enqueues_events_and_isolates_notifier_failure(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(webhook_enabled=True, webhook_url="https://hook.example.test"),
    )
    manager = JobManager(store, secretbox, settings)

    class FakeMigration:
        def __init__(self, status, error=None):
            self.status = status
            self.error = error

        def run(self):
            return TaskResult(self.status, self.error)

    manager.mail_factory = lambda *_args, **_kwargs: FakeMigration("completed")
    completed_id = manager.create_job(_job_config())
    manager._run_job(completed_id)
    assert store.get_job(completed_id)["status"] == "completed"
    assert any(
        row["job_id"] == completed_id and row["event"] == "completed" for row in store.list_notifications()
    )

    manager.mail_factory = lambda *_args, **_kwargs: FakeMigration("failed", "failed")
    failed_id = manager.create_job(_job_config())
    manager._run_job(failed_id)
    assert store.get_job(failed_id)["status"] == "failed"
    assert any(row["job_id"] == failed_id and row["event"] == "failed" for row in store.list_notifications())

    disabled_id = manager.create_job(_job_config(notify=False))
    store.set_job_notify_state(disabled_id, "failed", True)
    manager._run_job(disabled_id)
    assert not any(row["job_id"] == disabled_id for row in store.list_notifications())
    assert store.get_job_notify_state(disabled_id) == {"last_status": None, "success_notified": True}
    config = store.get_job(disabled_id)["config"]
    config["options"]["notify"] = True
    store.update_job(disabled_id, config=config)
    manager._run_job(disabled_id)
    assert any(
        row["job_id"] == disabled_id and row["event"] == "failed" for row in store.list_notifications()
    )

    class BrokenNotifier:
        def start(self):
            return None

        def stop(self):
            return None

        def job_finished(self, *_args, **_kwargs):
            raise RuntimeError("notifier down")

    isolated = JobManager(
        store,
        secretbox,
        settings,
        mail_factory=lambda *_args, **_kwargs: FakeMigration("completed"),
        notifier=BrokenNotifier(),
    )
    isolated_id = isolated.create_job(_job_config())
    isolated._run_job(isolated_id)
    assert store.get_job(isolated_id)["status"] == "completed"
    assert any("Notification enqueue failed" in item["message"] for item in store.get_events(isolated_id))


def test_notify_only_edit_keeps_copy_records(tmp_path):
    settings, store, secretbox = _store(tmp_path)
    manager = JobManager(store, secretbox, settings)
    job_id = manager.create_job(_job_config())
    store.update_job(job_id, status="completed")
    store.ledger_mark(job_id, "mail", "mid:copy", "done")
    edited = manager._load_config(store.get_job(job_id), resolve=False)
    edited.options.notify = False
    manager.edit_job(job_id, edited)
    assert store.ledger_counts(job_id, "mail") == {"done": 1}
    assert Options.from_dict({}).notify is True
    store.set_job_notify_state(job_id, "failed", False)
    notification_id = store.enqueue_notification("event", job_id, "webhook", "failed", {"event": "failed"})
    store.delete_job(job_id)
    assert store.get_job_notify_state(job_id) == {"last_status": None, "success_notified": False}
    assert not any(row["id"] == notification_id for row in store.list_notifications())


def test_payload_includes_redacted_truncated_errors_and_task_counts(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    config = asdict(_job_config())
    config["options"]["dry_run"] = True
    job_id = store.create_job("Snapshot job", config, None)
    store.reset_task(job_id, "mail", "completed")
    store.update_task(job_id, "mail", copied=3, updated=2, skipped=4, failed=1)
    store.reset_task(job_id, "contacts", "completed")
    store.update_task(job_id, "contacts", copied=99)
    job = store.get_job(job_id)
    job.update(
        started_at=100,
        finished_at=130,
        last_error=(
            "https://alice:pw@example.test/path password=plain token=abc secret=def Authorization: Bearer xyz"
        ),
    )
    payload = _payload(
        job,
        "failed",
        NotificationSettings(base_url="https://user:token@sync.example.test/app?token=secret"),
        store,
    )
    assert payload["job"]["counts"]["mail"] == {
        "copied": 3,
        "updated": 2,
        "skipped": 4,
        "failed": 1,
    }
    assert payload["job"]["duration_s"] == 30
    assert payload["job"]["dry_run"] is True
    assert "Dry run" in payload["title"]
    assert "Dry run" in payload["text"]
    assert "3 would copy" in payload["text"]
    assert "2 would update" in payload["text"]
    assert "99 would copy" not in payload["text"]
    assert payload["job"]["url"] == f"https://sync.example.test/app/jobs/{job_id}"
    sanitized_error = "https://***@example.test/path password=*** token=*** secret=*** Authorization: ***"
    assert payload["job"]["error"] == sanitized_error
    assert sanitized_error in payload["text"]
    assert "alice:pw" not in json.dumps(payload)
    assert "plain" not in json.dumps(payload)
    assert "abc" not in json.dumps(payload)
    assert "xyz" not in json.dumps(payload)
    job["last_error"] = "x" * 550
    assert len(_payload(job, "failed", NotificationSettings(), store)["job"]["error"]) == 500


def _settings_form(**overrides):
    form = {
        "base_url": "",
        "email_enabled": "",
        "smtp_host": "",
        "smtp_port": "587",
        "smtp_security": "starttls",
        "smtp_username": "",
        "smtp_password": "",
        "email_from": "",
        "email_to": "",
        "webhook_enabled": "on",
        "webhook_url": "https://hook.example.test",
        "webhook_format": "json",
        "webhook_header_name": "X-Test",
        "webhook_header_value": "",
        "on_failed": "on",
        "on_errors": "on",
        "on_review": "on",
        "on_success": "milestones",
        "digest": "off",
        "digest_time": "08:00",
        "digest_weekday": "0",
        "action": "save",
    }
    form.update(overrides)
    return form


def test_notification_settings_page_retains_secret_tests_and_env_readonly(tmp_path, monkeypatch):
    for variable in ENV_FIELDS.values():
        monkeypatch.delenv(variable, raising=False)
    settings, store, secretbox = _store(tmp_path)
    manager = JobManager(store, secretbox, settings)
    sent = []
    manager.notifier.dispatcher.sender = lambda cfg, channel, payload: sent.append(
        (channel, payload["event"])
    )
    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        first = client.post(
            "/settings/notifications",
            data=_settings_form(
                email_enabled="on",
                smtp_host="smtp.saved.test",
                smtp_username="alice",
                smtp_password="smtp-secret",
                email_from="sync@example.test",
                email_to="alice@example.test",
                webhook_header_value="header-secret",
            ),
        )
        assert first.status_code == 200
        second = client.post(
            "/settings/notifications",
            data=_settings_form(
                action="test_webhook",
                smtp_host="smtp.saved.test",
                smtp_username="alice",
                webhook_url="",
            ),
        )
        assert second.status_code == 200
        assert "Test notification sent" in second.text
        assert sent == [("webhook", "test")]
        loaded = load_notification_settings(store, secretbox, environ={})
        assert loaded.webhook_header_value == "header-secret"
        assert loaded.smtp_password == "smtp-secret"
        assert loaded.webhook_url == "https://hook.example.test"
        assert store.list_notifications()[0]["status"] == "sent"
        assert "header-secret" not in store.get_setting("notifications")
        assert "smtp-secret" not in store.get_setting("notifications")

        stored_settings = loaded
        stored_settings.smtp_host = "saved.smtp.test"
        save_notification_settings(store, secretbox, stored_settings)
        monkeypatch.setenv("EMAIL_SYNC_SMTP_HOST", "environment.smtp.test")
        response = client.get("/settings/notifications")
        assert response.status_code == 200
        assert "set by environment" in response.text
        assert 'value="environment.smtp.test" readonly' in response.text
        assert "https://hook.example.test/hook" not in response.text
        assert "https://hook.example.test…" in response.text
        assert "saved; leave blank to keep" in response.text
        general, email = response.text.split("<h2>Email</h2>", 1)
        assert "<h2>General</h2>" in general
        assert "Used for links to migration pages in notifications." in general
        assert "Application base URL" in general
        assert "Application base URL" not in email
        assert 'value="json" selected>Generic JSON</option>' in response.text
        assert ">ntfy</option>" in response.text
        assert ">Discord</option>" in response.text
        assert ">Slack</option>" in response.text
        assert ">Home Assistant</option>" in response.text
        effective = load_notification_settings(store, secretbox)
        assert effective.smtp_host == "environment.smtp.test"
        assert effective.email_enabled is True


def test_notification_destination_changes_clear_database_secrets(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            email_enabled=True,
            smtp_host="old.smtp.test",
            smtp_password="saved-smtp-password",
            email_from="sync@example.test",
            email_to="alice@example.test",
            webhook_enabled=True,
            webhook_url="https://old.example.test/hook",
            webhook_header_name="X-Token",
            webhook_header_value="saved-header-value",
        ),
    )
    manager = JobManager(store, secretbox, settings)
    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        response = client.post(
            "/settings/notifications",
            data=_settings_form(
                email_enabled="on",
                smtp_host="new.smtp.test",
                smtp_username="alice",
                email_from="sync@example.test",
                email_to="alice@example.test",
                webhook_enabled="on",
                webhook_url="https://new.example.test/hook",
            ),
        )
        assert response.status_code == 200
        assert "SMTP password was cleared because the SMTP host, port or encryption changed" in response.text
        assert "Webhook header value was cleared because the URL changed" in response.text
        assert (
            load_notification_settings(store, secretbox, environ={}).webhook_url
            == "https://new.example.test/hook"
        )
        cleared = client.post(
            "/settings/notifications",
            data=_settings_form(
                smtp_host="new.smtp.test",
                smtp_username="alice",
                webhook_url="",
                clear_webhook_url="on",
            ),
        )
        assert cleared.status_code == 200
    loaded = load_notification_settings(store, secretbox, environ={})
    assert loaded.smtp_host == "new.smtp.test"
    assert loaded.smtp_password == ""
    assert loaded.webhook_url == ""
    assert loaded.webhook_header_value == ""


def test_environment_secrets_lock_destination_fields_and_ignore_post(tmp_path, monkeypatch):
    _clear_notification_env(monkeypatch)
    monkeypatch.setenv("EMAIL_SYNC_SMTP_PASSWORD", "environment-smtp-secret")
    monkeypatch.setenv("EMAIL_SYNC_WEBHOOK_HEADER_VALUE", "environment-header-secret")
    settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            smtp_host="db.smtp.test",
            smtp_port=2525,
            smtp_security="ssl",
            smtp_username="db-user",
            webhook_url="https://db.webhook.test/hook",
        ),
    )
    manager = JobManager(store, secretbox, settings)
    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        page = client.get("/settings/notifications")
        assert 'value="db.smtp.test" readonly' in page.text
        assert 'value="2525" readonly' in page.text
        assert '<select name="smtp_security" disabled>' in page.text
        assert 'value="db-user" readonly' in page.text
        assert "locked while SMTP password is set by environment" in page.text
        assert "locked while header value is set by environment" in page.text
        assert "https://db.webhook.test/hook" not in page.text
        assert "https://db.webhook.test…" in page.text
        response = client.post(
            "/settings/notifications",
            data=_settings_form(
                smtp_host="changed.smtp.test",
                smtp_port="25",
                smtp_security="none",
                smtp_username="changed-user",
                webhook_url="https://changed.webhook.test/hook",
            ),
        )
        assert response.status_code == 200
    loaded = load_notification_settings(store, secretbox, environ={})
    assert loaded.smtp_host == "db.smtp.test"
    assert loaded.smtp_port == 2525
    assert loaded.smtp_security == "ssl"
    assert loaded.smtp_username == "db-user"
    assert loaded.webhook_url == "https://db.webhook.test/hook"


def test_job_notification_checkbox_defaults_on_and_preserves_saved_value(tmp_path):
    settings, store, secretbox = _store(tmp_path)
    manager = JobManager(store, secretbox, settings)
    job_id = manager.create_job(_job_config(notify=False))
    store.update_job(job_id, status="completed")
    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        new_form = client.get("/jobs/new")
        assert 'name="notify" checked' in new_form.text
        edit_form = client.get(f"/jobs/{job_id}/edit")
        assert 'name="notify" >' in edit_form.text


@pytest.mark.parametrize("change", [{"smtp_port": "25"}, {"smtp_security": "none"}])
def test_notification_smtp_transport_change_clears_password(tmp_path, monkeypatch, change):
    _clear_notification_env(monkeypatch)
    settings, store, secretbox = _store(tmp_path)
    save_notification_settings(
        store,
        secretbox,
        NotificationSettings(
            email_enabled=True,
            smtp_host="smtp.test",
            smtp_port=587,
            smtp_security="starttls",
            smtp_username="alice",
            smtp_password="saved-smtp-password",
            email_from="sync@example.test",
            email_to="alice@example.test",
        ),
    )
    form = _settings_form(
        email_enabled="on",
        smtp_host="smtp.test",
        smtp_username="alice",
        email_from="sync@example.test",
        email_to="alice@example.test",
        webhook_enabled="",
        webhook_url="",
    )
    with TestClient(create_app(settings, store, JobManager(store, secretbox, settings))) as client:
        same = client.post("/settings/notifications", data=form)
        assert "SMTP password was cleared" not in same.text
        assert load_notification_settings(store, secretbox, environ={}).smtp_password == "saved-smtp-password"
        response = client.post("/settings/notifications", data={**form, **change})
    assert response.status_code == 200
    assert "SMTP password was cleared because the SMTP host, port or encryption changed" in response.text
    assert load_notification_settings(store, secretbox, environ={}).smtp_password == ""
