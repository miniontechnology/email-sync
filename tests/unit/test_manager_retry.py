import threading
from collections import defaultdict
from types import SimpleNamespace

import pytest

import emailsync.jobs.manager as manager_module
from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.jobs.control import RunControl, TaskResult
from emailsync.jobs.manager import JobManager
from emailsync.options import Endpoint, JobConfig, Options


def _config(kinds, dry_run=False):
    endpoint_pairs = {
        "mail": (Endpoint("imap", host="mail.source"), Endpoint("imap", host="mail.dest")),
        "contacts": (
            Endpoint("carddav", url="https://contacts.source"),
            Endpoint("carddav", url="https://contacts.dest"),
        ),
        "calendars": (
            Endpoint("caldav", url="https://calendars.source"),
            Endpoint("caldav", url="https://calendars.dest"),
        ),
        "settings": (
            Endpoint("managesieve", host="settings.source"),
            Endpoint("managesieve", host="settings.dest"),
        ),
    }
    endpoints = {
        kind: {"source": pair[0], "dest": pair[1]} if kind in kinds else {"source": None, "dest": None}
        for kind, pair in endpoint_pairs.items()
    }
    return JobConfig("Retry pass", endpoints, Options(dry_run=dry_run, verify=False))


def _manager(tmp_path, config):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    notifier = SimpleNamespace(job_finished=lambda *_args, **_kwargs: None)
    manager = JobManager(store, secretbox, settings, notifier=notifier)
    job_id = store.create_job("Retry pass", {}, None)
    manager._load_config = lambda _job: config
    return manager, store, job_id


def _install_migrations(manager, sequences, monkeypatch):
    calls = defaultdict(int)
    controls = defaultdict(list)

    def migration(kind, control):
        controls[kind].append(control)

        class Migration:
            def run(self):
                calls[kind] += 1
                return sequences[kind].pop(0)

        return Migration()

    def mail_factory(_store, _job_id, _config, control, **_kwargs):
        return migration("mail", control)

    def dav_factory(_store, _job_id, kind, _config, control, **_kwargs):
        return migration(kind, control)

    manager.mail_factory = mail_factory
    manager.dav_factory = dav_factory

    def settings_factory(_store, _job_id, _config, control, log=None):
        return migration("settings", control)

    monkeypatch.setattr(manager_module, "SettingsMigration", settings_factory)
    return calls, controls


def test_retryable_result_runs_exactly_one_retry_and_returns_second_result(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_module, "RETRY_PASS_DELAY_SECONDS", 0)
    config = _config(("mail",))
    manager, store, job_id = _manager(tmp_path, config)
    first = TaskResult("completed_with_errors", "temporary", retryable=1)
    second = TaskResult("completed")
    calls, _controls = _install_migrations(manager, {"mail": [first, second]}, monkeypatch)
    control = RunControl()

    result = manager._run_kind(job_id, "mail", config, control)

    assert result is second
    assert calls["mail"] == 2
    events = store.get_events(job_id)
    assert [event["level"] for event in events] == ["info", "warning"]
    assert "completed" in events[0]["message"]
    assert "retrying them in 0 s" in events[1]["message"]


@pytest.mark.parametrize(
    ("kind", "dry_run", "first_result"),
    [
        ("mail", False, TaskResult("completed_with_errors", retryable=0)),
        ("mail", False, TaskResult("completed", retryable=1)),
        ("mail", True, TaskResult("completed_with_errors", retryable=1)),
        ("settings", False, TaskResult("completed_with_errors", retryable=1)),
    ],
)
def test_ineligible_result_runs_once(tmp_path, monkeypatch, kind, dry_run, first_result):
    monkeypatch.setattr(manager_module, "RETRY_PASS_DELAY_SECONDS", 0)
    config = _config((kind,), dry_run=dry_run)
    manager, _store, job_id = _manager(tmp_path, config)
    calls, _controls = _install_migrations(manager, {kind: [first_result]}, monkeypatch)

    result = manager._run_kind(job_id, kind, config, RunControl())

    assert result is first_result
    assert calls[kind] == 1


def test_second_retryable_result_does_not_trigger_a_third_run(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_module, "RETRY_PASS_DELAY_SECONDS", 0)
    config = _config(("mail",))
    manager, _store, job_id = _manager(tmp_path, config)
    first = TaskResult("completed_with_errors", retryable=1)
    second = TaskResult("completed_with_errors", retryable=1)
    calls, _controls = _install_migrations(manager, {"mail": [first, second]}, monkeypatch)

    result = manager._run_kind(job_id, "mail", config, RunControl())

    assert result is second
    assert calls["mail"] == 2


def test_stop_during_retry_cooldown_skips_second_run(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_module, "RETRY_PASS_DELAY_SECONDS", 0)
    config = _config(("mail",))
    manager, _store, job_id = _manager(tmp_path, config)
    first = TaskResult("completed_with_errors", retryable=1)
    calls, _controls = _install_migrations(manager, {"mail": [first]}, monkeypatch)
    parent = RunControl()
    child = parent.child()

    def stop_during_sleep(control, _seconds):
        control.stop("pause")
        return True

    monkeypatch.setattr(RunControl, "sleep", stop_during_sleep)

    result = manager._run_kind(job_id, "mail", config, child)

    assert result is first
    assert calls["mail"] == 1
    assert parent.stopped


def test_manager_passes_distinct_controls_and_pause_stops_all_kinds(tmp_path):
    kinds = ("mail", "contacts", "calendars")
    config = _config(kinds)
    manager, store, job_id = _manager(tmp_path, config)
    controls = defaultdict(list)
    lock = threading.Lock()
    started = threading.Event()
    started_count = 0

    def migration(kind, control):
        controls[kind].append(control)

        class Migration:
            def run(self):
                nonlocal started_count
                with lock:
                    started_count += 1
                    if started_count == len(kinds):
                        started.set()
                return TaskResult("paused" if control.sleep(30) else "completed")

        return Migration()

    def mail_factory(_store, _job_id, _config, control, **_kwargs):
        return migration("mail", control)

    def dav_factory(_store, _job_id, kind, _config, control, **_kwargs):
        return migration(kind, control)

    manager.mail_factory = mail_factory
    manager.dav_factory = dav_factory
    worker = threading.Thread(target=manager._run_job, args=(job_id,))
    worker.start()
    assert started.wait(2)

    assert manager.pause(job_id)
    worker.join(2)

    assert not worker.is_alive()
    assert store.get_job(job_id)["status"] == "paused"
    assert set(controls) == set(kinds)
    assert all(len(controls[kind]) == 1 for kind in kinds)
    assert len({id(control) for values in controls.values() for control in values}) == len(kinds)
    assert all(control.stopped for values in controls.values() for control in values)
