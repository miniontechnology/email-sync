import imaplib
import json
import threading
import time

import pytest

from emailsync import db
from emailsync.errors import DailyLimitError, PermanentError, RunStopped, ThrottledError, TransientError
from emailsync.jobs.control import RunControl
from emailsync.jobs.retry import DAILY_LIMIT_MAX_SECONDS, MAX_ATTEMPTS, MAX_THROTTLES
from emailsync.mail.pipeline import MailMigration
from emailsync.options import Endpoint, JobConfig, Options
from tests.unit.fakes import FakeMail, FakeMailState, factories


def make_config(options=None):
    return JobConfig(
        "fake migration",
        {
            "mail": {
                "source": Endpoint("imap", host="source"),
                "dest": Endpoint("imap", host="dest"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        options or Options(verify=False, workers=2),
    )


def run_migration(store, job_id, state, options=None, control=None):
    source_factory, dest_factory = factories(state)
    migration = MailMigration(
        store,
        job_id,
        make_config(options),
        control or RunControl(),
        source_factory=source_factory,
        dest_factory=dest_factory,
    )
    return migration.run()


class ImmediateThrottleControl(RunControl):
    def __init__(self):
        super().__init__()
        self.throttle_delays = []
        self.pending_waits = 0
        self.throttle_waits = 0

    def throttle(self, seconds, reason=None):
        self.throttle_delays.append(seconds)
        self.pending_waits += 1

    def wait_throttle(self, on_wait=None):
        if self.pending_waits:
            self.pending_waits -= 1
            self.throttle_waits += 1
        return self.stopped

    def sleep(self, _seconds):
        return self.stopped


class StopAfterThrottleControl(RunControl):
    def __init__(self):
        super().__init__()
        self.throttled = False

    def throttle(self, seconds, reason=None):
        self.throttled = True
        return super().throttle(seconds)

    def wait_throttle(self, on_wait=None):
        if self.throttled:
            self.stop("pause")
            return True
        return False


def make_store(tmp_path):
    store = db.Store(tmp_path / "sync.db")
    return store, store.create_job("fake", {}, None)


def test_full_copy_then_rerun_is_idempotent(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"]), FakeMail("mid:b", b"b", ["INBOX"])]})
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.destination == {"INBOX": ["mid:a", "mid:b"]}
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.destination == {"INBOX": ["mid:a", "mid:b"]}
    task = store.get_tasks(job_id)[0]
    assert task["already"] == 2
    assert task["copied"] == 0
    assert task["updated"] == 0


def test_verify_reuses_destination_cache_for_known_and_new_messages(tmp_path):
    store, job_id = make_store(tmp_path)
    messages = [FakeMail(f"mid:{number}", str(number).encode(), ["INBOX"]) for number in range(4)]
    state = FakeMailState({"INBOX": messages})
    options = Options(verify=True, workers=1)

    assert run_migration(store, job_id, state, options).status == "completed"
    assert state.dest_instances[-1].header_fetch_count == 4

    state.dest_instances.clear()
    assert run_migration(store, job_id, state, options).status == "completed"
    assert state.dest_instances[-1].header_fetch_count == 0


def test_full_check_schedule_logs_and_updates_only_successful_full_runs(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("emailsync.mail.pipeline.time.time", lambda: clock[0])
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": []})

    assert run_migration(store, job_id, state).status == "completed"
    assert store.get_job(job_id)["last_full_check_at"] == 1000.0
    assert [event["message"] for event in store.get_events(job_id)] == [
        "Full check: re-reading all folders (scheduled every 24 h)"
    ]

    clock[0] += 3600
    assert run_migration(store, job_id, state).status == "completed"
    assert store.get_job(job_id)["last_full_check_at"] == 1000.0
    assert store.get_events(job_id)[0]["message"] == "Quick check: only changes since the last run were read"

    clock[0] += 1
    assert (
        run_migration(store, job_id, state, Options(full_check_hours=0, verify=False)).status == "completed"
    )
    assert store.get_job(job_id)["last_full_check_at"] == clock[0]
    assert store.get_events(job_id)[0]["message"] == "Full check: re-reading all folders (every run)"


def test_full_check_timestamp_is_not_updated_for_paused_cancelled_or_failed_runs(tmp_path):
    for reason, expected in (("pause", "paused"), ("cancel", "cancelled"), ("failed", "failed")):
        store, job_id = make_store(tmp_path / reason)
        state = FakeMailState({"INBOX": []})
        source_factory, dest_factory = factories(state)
        control = RunControl()
        if reason == "failed":
            control.abort(RuntimeError("stop"))
        else:
            control.stop(reason)
        migration = MailMigration(
            store,
            job_id,
            make_config(),
            control,
            source_factory=source_factory,
            dest_factory=dest_factory,
        )

        assert migration.run().status == expected
        assert store.get_job(job_id)["last_full_check_at"] is None


def test_completed_with_errors_counts_as_a_successful_full_check(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.upload_fail_after["mid:a"] = 0

    assert run_migration(store, job_id, state).status == "completed_with_errors"
    assert store.get_job(job_id)["last_full_check_at"] is not None


def test_daily_limit_failure_is_retried_on_a_later_run(tmp_path, monkeypatch):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:daily", b"message", ["INBOX"])]})
    state.append_errors = [DailyLimitError("daily limit reached")]
    control = ImmediateThrottleControl()
    monkeypatch.setattr(control, "note_daily_limit", lambda _key=None: DAILY_LIMIT_MAX_SECONDS + 1)

    first_run = run_migration(store, job_id, state, Options(verify=False, workers=1), control=control)

    assert first_run.status == "completed_with_errors"
    assert first_run.retryable == 0
    assert state.upload_count == 1
    assert state.destination.get("INBOX", []) == []
    assert store.ledger_items(job_id, "mail")[0]["status"] == db.FAILED

    second_run = run_migration(store, job_id, state, Options(verify=False, workers=1), control=control)

    assert second_run.status == "completed"
    assert state.destination["INBOX"] == ["mid:daily"]


def test_destination_preseeded_by_other_tool_copies_only_missing(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail(f"mid:{n}", str(n).encode(), ["INBOX"]) for n in range(4)]})
    state.destination["INBOX"] = ["mid:0", "mid:2"]
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.destination["INBOX"] == ["mid:0", "mid:2", "mid:1", "mid:3"]


def test_duplicate_message_ids_preserve_source_copy_count(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState(
        {
            "INBOX": [
                FakeMail("mid:duplicate", b"one", ["INBOX"]),
                FakeMail("mid:duplicate", b"two", ["INBOX"]),
                FakeMail("mid:duplicate", b"three", ["INBOX"]),
            ]
        }
    )
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.destination["INBOX"].count("mid:duplicate") == 3


def test_duplicate_message_ids_in_other_folders_keep_flag_updates_separate(tmp_path):
    store, job_id = make_store(tmp_path)
    inbox_message = FakeMail("mid:duplicate", b"inbox copy", ["INBOX"])
    work_message = FakeMail("mid:duplicate", b"work copy", ["Work"])
    state = FakeMailState({"INBOX": [inbox_message], "Work": [work_message]})
    assert run_migration(store, job_id, state).status == "completed"

    inbox_message.flags = ("\\Seen",)
    assert run_migration(store, job_id, state).status == "completed"
    assert state.dest_flags[("INBOX", "mid:duplicate")] == frozenset({"\\seen"})
    assert state.dest_flags[("Work", "mid:duplicate")] == frozenset()


def test_ambiguous_destination_copies_preserve_baseline_and_warn(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:ambiguous", b"body", ["INBOX"], flags=("\\Seen",))
    state = FakeMailState({"INBOX": [message]})
    state.destination["INBOX"] = ["mid:ambiguous", "mid:ambiguous"]

    assert run_migration(store, job_id, state).status == "completed"
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.SKIPPED
    assert row["info"] is None
    assert store.get_tasks(job_id)[0]["updated"] == 0
    assert any(
        "1 message(s) had ambiguous destination copies" in event["message"]
        for event in store.get_events(job_id)
    )


def test_multi_target_copies_one_source_to_each_folder(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"All Mail": [FakeMail("mid:labelled", b"mail", ["INBOX", "Work"])]})
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.destination == {"INBOX": ["mid:labelled"], "Work": ["mid:labelled"]}


def test_transient_source_failure_retries(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.transient_fetches = 1
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.destination["INBOX"] == ["mid:a"]


def test_stalwart_rate_limit_retries_append_with_parsed_wait(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.append_errors = [imaplib.IMAP4.error("[LIMIT] Too many requests, retry in 23 seconds")]
    control = ImmediateThrottleControl()

    result = run_migration(
        store,
        job_id,
        state,
        Options(verify=False, workers=1),
        control=control,
    )

    assert result.status == "completed"
    assert store.ledger_items(job_id, "mail")[0]["status"] == db.DONE
    assert state.destination["INBOX"] == ["mid:a"]
    assert len(control.throttle_delays) == 1
    assert 23 <= control.throttle_delays[0] <= 23 * 1.1
    assert control.throttle_waits == 1


def test_multi_folder_append_retry_skips_completed_folder(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"All Mail": [FakeMail("mid:multi", b"mail", ["INBOX", "Work"])]})
    state.append_errors_by_folder["Work"] = [
        imaplib.IMAP4.error("[LIMIT] Too many requests, retry in 13 seconds")
    ]
    control = ImmediateThrottleControl()

    result = run_migration(
        store,
        job_id,
        state,
        Options(verify=False, workers=1),
        control=control,
    )

    assert result.status == "completed"
    assert state.destination == {"INBOX": ["mid:multi"], "Work": ["mid:multi"]}
    assert store.ledger_items(job_id, "mail")[0]["dest_ref"] == "INBOX:1:1;Work:1:1"
    assert len(control.throttle_delays) == 1
    assert 13 <= control.throttle_delays[0] <= 13 * 1.1
    assert control.throttle_waits == 1


def test_eof_after_throttle_wait_reconnects_and_retries_append(tmp_path, monkeypatch):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.append_errors = [
        imaplib.IMAP4.error("[LIMIT] Too many requests, try again in 9 seconds"),
        EOFError("connection closed"),
    ]
    control = ImmediateThrottleControl()
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)

    result = run_migration(
        store,
        job_id,
        state,
        Options(verify=False, workers=1),
        control=control,
    )

    assert result.status == "completed"
    assert store.ledger_items(job_id, "mail")[0]["status"] == db.DONE
    assert state.dest_reconnects == 1
    assert len(control.throttle_delays) == 1
    assert 9 <= control.throttle_delays[0] <= 9 * 1.1
    assert control.throttle_waits == 1


def test_server_permanent_append_rejection_remains_failed(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.append_errors = [imaplib.IMAP4.error("Message rejected")]
    control = ImmediateThrottleControl()

    result = run_migration(
        store,
        job_id,
        state,
        Options(verify=False, workers=1),
        control=control,
    )

    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert store.ledger_items(job_id, "mail")[0]["status"] == db.FAILED
    assert control.throttle_delays == []


def test_oversized_message_is_failed_without_retry_and_run_continues(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState(
        {
            "INBOX": [
                FakeMail("mid:large", b"x" * (2 * 1024 * 1024), ["INBOX"]),
                FakeMail("mid:small", b"small", ["INBOX"]),
            ]
        }
    )
    state.append_errors = [PermanentError("Destination rejected the message as too large (2.0 MB): [TOOBIG]")]

    result = run_migration(store, job_id, state, Options(verify=False, workers=1))

    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert state.destination["INBOX"] == ["mid:small"]
    assert state.upload_count == 2
    failed = next(row for row in store.ledger_items(job_id, "mail") if row["match_key"] == "mid:large")
    assert failed["status"] == db.FAILED
    assert "2.0 MB" in failed["error"]


def test_transient_upload_failures_are_counted_as_retryable(tmp_path, monkeypatch):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.append_errors = [TransientError("temporary upload failure") for _ in range(MAX_ATTEMPTS)]
    control = ImmediateThrottleControl()
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)

    result = run_migration(store, job_id, state, control=control)

    assert result.status == "completed_with_errors"
    assert result.retryable == 1


def test_exhausted_throttle_is_not_counted_as_retryable(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.append_errors = [imaplib.IMAP4.error("[LIMIT] Too many requests") for _ in range(MAX_THROTTLES + 1)]

    result = run_migration(store, job_id, state, control=ImmediateThrottleControl())

    assert result.status == "completed_with_errors"
    assert result.retryable == 0


def test_vanished_source_message_is_not_counted_as_retryable(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    source_factory, dest_factory = factories(state)

    def vanished_source_factory(endpoint, options):
        source = source_factory(endpoint, options)
        source.fetch_meta = lambda _scope, _uids: {}
        return source

    result = MailMigration(
        store,
        job_id,
        make_config(),
        RunControl(),
        source_factory=vanished_source_factory,
        dest_factory=dest_factory,
    ).run()

    assert result.status == "completed_with_errors"
    assert result.retryable == 0


def test_permanent_item_error_does_not_stop_other_items_and_retries_later(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"]), FakeMail("mid:b", b"b", ["INBOX"])]})
    state.upload_fail_after["mid:a"] = 0
    result = run_migration(store, job_id, state)
    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert state.destination == {"INBOX": ["mid:b"]}
    assert run_migration(store, job_id, state).status == "completed"
    assert state.destination["INBOX"].count("mid:a") == 1


def test_dry_run_does_not_write_ledger_or_destination(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    result = run_migration(store, job_id, state, Options(dry_run=True, verify=False))
    assert result.status == "completed"
    assert state.destination == {}
    assert store.ledger_counts(job_id, "mail") == {}


def test_verify_marks_disappeared_destination_item_failed(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.drop_uploads = True
    result = run_migration(store, job_id, state, Options(verify=True, workers=1))
    assert result.status == "completed_with_errors"
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.FAILED
    assert row["error"] == "missing in destination after copy (verify)"


def test_verify_detects_message_expunge_after_upload(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.expunge_after_upload = True

    result = run_migration(store, job_id, state, Options(verify=True, workers=1))

    assert result.status == "completed_with_errors"
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.FAILED
    assert row["error"] == "missing in destination after copy (verify)"


def test_resume_reconciles_uploading_ledger_against_destination(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.destination["INBOX"] = ["mid:a"]
    store.ledger_mark(
        job_id, "mail", "INBOX|1|1", db.UPLOADING, match_key="mid:a", targets=["INBOX"], count_attempt=True
    )
    assert run_migration(store, job_id, state).status == "completed"
    assert state.destination["INBOX"] == ["mid:a"]
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.SKIPPED
    assert row["attempts"] == 1


def test_pause_and_cancel_return_without_creating_ledger_rows(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    source_factory, dest_factory = factories(state)
    control = RunControl()
    control.stop("pause")
    paused = MailMigration(store, job_id, make_config(), control, source_factory, dest_factory).run()
    assert paused.status == "paused"
    assert store.ledger_counts(job_id, "mail") == {}

    store, job_id = make_store(tmp_path / "cancel")
    control = RunControl()
    control.stop("cancel")
    cancelled = MailMigration(store, job_id, make_config(), control, source_factory, dest_factory).run()
    assert cancelled.status == "cancelled"
    assert store.ledger_counts(job_id, "mail") == {}


def test_pause_during_copy_does_not_record_item_failure(tmp_path):
    store, job_id = make_store(tmp_path)
    state = FakeMailState({"INBOX": [FakeMail("mid:a", b"a", ["INBOX"])]})
    state.append_errors = [ThrottledError("slow down", 30)]

    result = run_migration(
        store,
        job_id,
        state,
        options=Options(verify=False, workers=1),
        control=StopAfterThrottleControl(),
    )

    assert result.status == "paused"
    assert store.get_tasks(job_id)[0]["failed"] == 0
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.UPLOADING
    assert not any(event["level"] == "error" for event in store.get_events(job_id))


def test_pause_during_scan_waits_for_inflight_upload(tmp_path, monkeypatch):
    store, job_id = make_store(tmp_path)
    state = FakeMailState(
        {"INBOX": [FakeMail(f"mid:{number}", str(number).encode(), ["INBOX"]) for number in range(3)]}
    )
    control = RunControl()
    upload_started = threading.Event()
    release_upload = threading.Event()
    upload_finished = threading.Event()
    scan_paused = threading.Event()
    run_returned = threading.Event()
    order = []
    order_lock = threading.Lock()
    source_factory, base_dest_factory = factories(state)
    monkeypatch.setattr("emailsync.mail.pipeline.MAX_BATCH_MESSAGES", 1)

    def blocking_source_factory(endpoint, options):
        source = source_factory(endpoint, options)
        fetch_meta = source.fetch_meta

        def fetch_meta_with_pause(scope, uids):
            metas = fetch_meta(scope, uids)
            pause_uid = state.messages["INBOX"][2].uid

            class BlockingMetadata(dict):
                def get(self, uid, default=None):
                    if uid == pause_uid:
                        if not upload_started.wait(timeout=5):
                            raise AssertionError("worker upload did not start")
                        with order_lock:
                            order.append("scan_paused")
                        control.stop("pause")
                        scan_paused.set()
                        raise RunStopped("Run stopped during scan")
                    return super().get(uid, default)

            return BlockingMetadata(metas)

        source.fetch_meta = fetch_meta_with_pause
        return source

    def blocking_dest_factory(endpoint, options):
        destination = base_dest_factory(endpoint, options)
        upload = destination.upload

        def upload_while_blocked(*args, **kwargs):
            upload_started.set()
            if not release_upload.wait(timeout=5):
                raise AssertionError("upload was not released")
            result = upload(*args, **kwargs)
            upload_finished.set()
            with order_lock:
                order.append("upload_finished")
            return result

        destination.upload = upload_while_blocked
        return destination

    migration = MailMigration(
        store,
        job_id,
        make_config(),
        control,
        source_factory=blocking_source_factory,
        dest_factory=blocking_dest_factory,
    )
    results = []

    def run():
        results.append(migration.run())
        with order_lock:
            order.append("run_return")
        run_returned.set()

    def release_later():
        if upload_started.wait(timeout=5):
            time.sleep(1.25)
            release_upload.set()

    runner = threading.Thread(target=run, daemon=True)
    releaser = threading.Thread(target=release_later, daemon=True)
    runner.start()
    releaser.start()
    try:
        assert scan_paused.wait(timeout=5)
        assert run_returned.wait(timeout=5)
        assert upload_finished.wait(timeout=5)
    finally:
        release_upload.set()
        runner.join(timeout=5)
        releaser.join(timeout=5)

    assert results[0].status == "paused"
    assert order.index("upload_finished") < order.index("run_return")


def test_pause_during_state_reconcile_does_not_advance_baseline(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:flags", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    assert run_migration(store, job_id, state).status == "completed"
    row = store.ledger_items(job_id, "mail")[0]
    old_info = row["info"]
    message.flags = ("\\Seen",)
    source_factory, base_dest_factory = factories(state)

    def dest_factory(endpoint, options):
        destination = base_dest_factory(endpoint, options)

        def apply_state(_changes, retry):
            def fail():
                raise ThrottledError("slow down", 30)

            return retry(fail)

        destination.apply_state = apply_state
        return destination

    control = StopAfterThrottleControl()
    result = MailMigration(
        store,
        job_id,
        make_config(),
        control,
        source_factory=source_factory,
        dest_factory=dest_factory,
    ).run()

    assert result.status == "paused"
    assert store.get_tasks(job_id)[0]["failed"] == 0
    updated_row = store.ledger_items(job_id, "mail")[0]
    assert updated_row["info"] == old_info
    assert updated_row["status"] == row["status"]
    assert not any(event["level"] == "error" for event in store.get_events(job_id))


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (TransientError("temporary state update failure"), 1),
        (PermanentError("permanent state update failure"), 0),
    ],
)
def test_state_apply_per_change_errors_set_retryable_count(tmp_path, error, retryable):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:state-error", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    assert run_migration(store, job_id, state).status == "completed"
    message.flags = ("\\Seen",)
    source_factory, base_dest_factory = factories(state)

    def dest_factory(endpoint, options):
        destination = base_dest_factory(endpoint, options)

        def apply_state(changes, retry):
            return {change.source_key: error for change in changes}

        destination.apply_state = apply_state
        return destination

    result = MailMigration(
        store,
        job_id,
        make_config(),
        RunControl(),
        source_factory=source_factory,
        dest_factory=dest_factory,
    ).run()

    assert result.status == "completed_with_errors"
    assert result.retryable == retryable
    row = store.ledger_items(job_id, "mail")[0]
    assert row["error"] == str(error)
    assert any(str(error) in event["message"] for event in store.get_events(job_id))


def test_whole_state_apply_transient_error_counts_each_change_as_retryable(tmp_path):
    store, job_id = make_store(tmp_path)
    first = FakeMail("mid:state-error-a", b"a", ["INBOX"])
    second = FakeMail("mid:state-error-b", b"b", ["INBOX"])
    state = FakeMailState({"INBOX": [first, second]})
    assert run_migration(store, job_id, state).status == "completed"
    first.flags = ("\\Seen",)
    second.flags = ("\\Flagged",)
    source_factory, base_dest_factory = factories(state)

    def dest_factory(endpoint, options):
        destination = base_dest_factory(endpoint, options)

        def apply_state(_changes, retry):
            raise TransientError("temporary state update failure")

        destination.apply_state = apply_state
        return destination

    result = MailMigration(
        store,
        job_id,
        make_config(),
        RunControl(),
        source_factory=source_factory,
        dest_factory=dest_factory,
    ).run()

    assert result.status == "completed_with_errors"
    assert result.retryable == 2
    assert all(row["error"] == "temporary state update failure" for row in store.ledger_items(job_id, "mail"))


def test_settled_flags_sync_without_upload_and_updates_baseline(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:flags", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    assert run_migration(store, job_id, state).status == "completed"
    row = store.ledger_items(job_id, "mail")[0]
    baseline = json.loads(row["info"])
    assert baseline == {"flags": [], "src_targets": ["INBOX"]}
    body_fetch_count = state.body_fetch_count

    message.flags = ("\\Seen", "\\Flagged")
    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert state.dest_flags[("INBOX", "mid:flags")] == frozenset({"\\seen", "\\flagged"})
    assert state.upload_count == 1
    assert state.body_fetch_count == body_fetch_count
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert json.loads(store.ledger_items(job_id, "mail")[0]["info"])["flags"] == ["\\flagged", "\\seen"]

    result = run_migration(store, job_id, state)
    assert result.status == "completed"
    assert store.get_tasks(job_id)[0]["updated"] == 0


def test_destination_only_flags_survive_source_flag_update(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:flags", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    run_migration(store, job_id, state)
    state.dest_flags[("INBOX", "mid:flags")] = frozenset({"$destination"})
    message.flags = ("\\Seen",)

    assert run_migration(store, job_id, state).status == "completed"
    assert state.dest_flags[("INBOX", "mid:flags")] == frozenset({"$destination", "\\seen"})


def test_labels_add_and_remove_keep_or_remove_without_reupload(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:labels", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    run_migration(store, job_id, state)

    message.targets = ["INBOX", "Work"]
    assert run_migration(store, job_id, state).status == "completed"
    assert state.destination == {"INBOX": ["mid:labels"], "Work": ["mid:labels"]}
    assert state.upload_count == 1
    assert store.ledger_items(job_id, "mail")[0]["targets"] == ["INBOX", "Work"]

    message.targets = ["INBOX"]
    assert run_migration(store, job_id, state).status == "completed"
    assert state.destination["Work"] == ["mid:labels"]
    assert state.upload_count == 1

    message.targets = ["INBOX", "Work"]
    assert run_migration(store, job_id, state).status == "completed"
    assert store.ledger_items(job_id, "mail")[0]["info"]

    message.targets = ["INBOX"]
    result = run_migration(store, job_id, state, Options(verify=False, remove_stale_labels=True, workers=1))
    assert result.status == "completed"
    assert state.destination["Work"] == []
    assert state.destination["INBOX"] == ["mid:labels"]
    assert state.upload_count == 1


def test_disabled_sync_and_dry_run_do_not_change_destination_or_baseline(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:flags", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    run_migration(store, job_id, state)
    row = store.ledger_items(job_id, "mail")[0]
    original_info = row["info"]

    message.flags = ("\\Seen",)
    message.targets = ["INBOX", "Work"]
    assert (
        run_migration(store, job_id, state, Options(verify=False, sync_flags_labels=False)).status
        == "completed"
    )
    assert state.dest_flags[("INBOX", "mid:flags")] == frozenset()
    assert state.destination.get("Work") is None
    assert store.ledger_items(job_id, "mail")[0]["targets"] == ["INBOX"]
    assert store.ledger_items(job_id, "mail")[0]["info"] == original_info

    result = run_migration(store, job_id, state, Options(verify=False, dry_run=True))
    assert result.status == "completed"
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert state.dest_flags[("INBOX", "mid:flags")] == frozenset()
    assert store.ledger_items(job_id, "mail")[0]["info"] == original_info


def test_preseeded_copy_gets_state_in_same_run(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:seeded", b"body", ["INBOX"], flags=("\\Seen",))
    state = FakeMailState({"INBOX": [message]})
    state.destination["INBOX"] = ["mid:seeded"]
    state.dest_flags[("INBOX", "mid:seeded")] = frozenset({"\\seen"})

    assert run_migration(store, job_id, state).status == "completed"
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.SKIPPED
    assert state.dest_flags[("INBOX", "mid:seeded")] == frozenset({"\\seen"})
    assert json.loads(row["info"]) == {"flags": ["\\seen"], "src_targets": ["INBOX"]}
    assert store.get_tasks(job_id)[0]["updated"] == 0
    assert state.upload_count == 0
    assert state.body_fetch_count == 0


def test_state_apply_failure_preserves_baseline_and_succeeds_next_run(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:failure", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    run_migration(store, job_id, state)
    row = store.ledger_items(job_id, "mail")[0]
    original_info = row["info"]
    message.flags = ("\\Seen",)
    state.apply_failures["INBOX|1|1"] = 1

    result = run_migration(store, job_id, state)
    assert result.status == "completed_with_errors"
    row = store.ledger_items(job_id, "mail")[0]
    assert row["status"] == db.DONE
    assert row["info"] == original_info
    assert row["error"] == "injected state update failure"

    assert run_migration(store, job_id, state).status == "completed"
    row = store.ledger_items(job_id, "mail")[0]
    assert json.loads(row["info"])["flags"] == ["\\seen"]
    assert row["error"] is None
    assert state.upload_count == 1


def test_missing_settled_copy_warns_without_reupload(tmp_path):
    store, job_id = make_store(tmp_path)
    message = FakeMail("mid:missing", b"body", ["INBOX"])
    state = FakeMailState({"INBOX": [message]})
    run_migration(store, job_id, state)
    state.destination["INBOX"].clear()

    assert run_migration(store, job_id, state).status == "completed"
    assert state.upload_count == 1
    assert any(
        "1 already-copied message(s) weren't found" in event["message"] for event in store.get_events(job_id)
    )
