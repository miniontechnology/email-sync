import re

import pytest
from fastapi.testclient import TestClient

from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.jobs.manager import JobManager
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import _parse_bulk_users, create_app


def make_bulk_system(tmp_path, admin_mode="stalwart", separator="*"):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    account_id = store.create_account(
        "Mailbox admin",
        {
            "type": "imap",
            "host": "mail.example.test",
            "url": "https://mail.example.test",
            "username": "admin@example.test",
            "auth_method": "password",
            "admin_mode": admin_mode,
            "master_separator": separator,
        },
        secretbox.encrypt({"password": "admin-secret"}),
    )
    manager = JobManager(store, secretbox, settings)
    manager._scheduler_loop = lambda: None
    return settings, store, manager, account_id


def bulk_form(account_id, users, **overrides):
    data = {
        "name": "",
        "users": users,
        "mail_source_type": "imap",
        "mail_source_account_id": str(account_id),
        "mail_dest_type": "imap",
        "mail_dest_account_id": str(account_id),
        "workers": "1",
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("alice@example.test", [("alice@example.test", "alice@example.test")]),
        ("alice@example.test, bob@example.test", [("alice@example.test", "bob@example.test")]),
        ("alice@example.test bob@example.test", [("alice@example.test", "bob@example.test")]),
        ("alice@example.test -> bob@example.test", [("alice@example.test", "bob@example.test")]),
        ("alice@example.test → bob@example.test", [("alice@example.test", "bob@example.test")]),
        ("alice@example.test\tbob@example.test", [("alice@example.test", "bob@example.test")]),
        (
            "# comment\n\nalice@example.test\n# another comment\nbob@example.test -> carol@example.test",
            [
                ("alice@example.test", "alice@example.test"),
                ("bob@example.test", "carol@example.test"),
            ],
        ),
    ],
)
def test_bulk_user_syntax(text, expected):
    users, errors = _parse_bulk_users(text)

    assert [(source, destination) for _, source, destination in users] == expected
    assert errors == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a b c", "line 1: more than two addresses"),
        ("a%bad", "line 1: invalid act_as"),
        ("a one\n a two", "line 2: source mailbox is repeated"),
        ("a one\nb one", "line 2: destination mailbox is repeated"),
        ("# comment\n\n", "Bulk create: enter at least one user."),
        ("a -> b -> c", "line 1: more than two addresses"),
    ],
)
def test_bulk_user_syntax_errors_include_line_numbers(text, expected):
    _users, errors = _parse_bulk_users(text)

    assert any(expected in error for error in errors)


def test_bulk_form_previews_without_creating_and_confirm_creates_dry_runs(tmp_path):
    settings, store, manager, account_id = make_bulk_system(tmp_path)
    form = bulk_form(
        account_id,
        "# users\nalice@example.test\nbob@old.example.test -> bob@new.example.test",
        name="Department",
    )
    with TestClient(create_app(settings, store, manager), follow_redirects=False) as client:
        bulk_page = client.get("/jobs/bulk")
        dashboard = client.get("/")
        preview = client.post("/jobs/bulk", data=form)

        assert preview.status_code == 200
        assert "Department: alice@example.test → alice@example.test" in preview.text
        assert "bob@old.example.test" in preview.text
        assert 'name="confirm" value="1"' in preview.text
        assert '<button class="button secondary" type="submit">Update preview</button>' in preview.text
        assert 'name="mail_source_act_as"' not in bulk_page.text
        assert 'name="users" required' in bulk_page.text
        assert "Connection tests use the first user." in bulk_page.text
        assert 'name="dry_run" checked disabled' in bulk_page.text
        assert "Bulk migrations start as dry runs." in bulk_page.text
        assert 'name="csrf_token"' in bulk_page.text
        assert 'href="/jobs/bulk"' in dashboard.text
        assert store.list_jobs() == []

        confirmed = client.post("/jobs/bulk", data={**form, "confirm": "1"})

    assert confirmed.status_code == 303
    batch = confirmed.headers["location"].rsplit("/", 1)[-1]
    assert re.fullmatch(r"[0-9a-f]{32}", batch)
    jobs = store.list_jobs()
    assert len(jobs) == 2
    assert {job["config"]["options"]["bulk_batch"] for job in jobs} == {batch}
    assert all(job["config"]["options"]["dry_run"] for job in jobs)
    assert all(job["status"] == "queued" for job in jobs)
    by_name = {job["name"]: job["config"] for job in jobs}
    assert (
        by_name["Department: alice@example.test → alice@example.test"]["endpoints"]["mail"]["source"][
            "act_as"
        ]
        == "alice@example.test"
    )
    assert (
        by_name["Department: bob@old.example.test → bob@new.example.test"]["endpoints"]["mail"]["dest"][
            "act_as"
        ]
        == "bob@new.example.test"
    )
    with TestClient(create_app(settings, store, manager)) as client:
        batch_page = client.get(f"/jobs/bulk/{batch}")
    assert batch_page.status_code == 200
    assert "Run all for real" in batch_page.text
    assert 'name="csrf_token"' in batch_page.text
    assert f'href="/jobs/{jobs[0]["id"]}"' in batch_page.text


@pytest.mark.parametrize(
    ("admin_mode", "users", "overrides", "expected"),
    [
        ("", "alice@example.test", {}, "mail source must use a saved account with admin access"),
        ("master", "alice*other@example.test", {}, "line 1: invalid act_as"),
        (
            "stalwart",
            "alice@example.test\nalice@example.test -> second@example.test",
            {},
            "line 2: source mailbox is repeated",
        ),
        ("stalwart", "alice@example.test", {"mail_source_type": "mbox"}, "cannot use file/mbox"),
        (
            "stalwart",
            "alice@example.test",
            {"mail_source_account_id": "", "mail_dest_account_id": ""},
            "must use a saved account with admin access",
        ),
    ],
)
def test_bulk_validation_errors_create_no_jobs(tmp_path, admin_mode, users, overrides, expected):
    settings, store, manager, account_id = make_bulk_system(tmp_path, admin_mode=admin_mode)
    form = bulk_form(account_id, users, **overrides)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post("/jobs/bulk", data={**form, "confirm": "1"})

    assert response.status_code == 422
    assert expected in response.text
    assert store.list_jobs() == []


def test_bulk_duplicate_existing_job_is_reported(tmp_path):
    settings, store, manager, account_id = make_bulk_system(tmp_path)
    existing = JobConfig(
        "Existing migration",
        {
            "mail": {
                "source": Endpoint("imap", account_id=account_id, act_as="alice@example.test"),
                "dest": Endpoint("imap", account_id=account_id, act_as="alice@example.test"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    manager.create_job(existing)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/jobs/bulk",
            data={**bulk_form(account_id, "alice@example.test"), "confirm": "1"},
        )

    assert response.status_code == 422
    assert "line 1: already has a migration: Existing migration" in response.text
    assert len(store.list_jobs()) == 1


def manual_job_config(batch, dry_run):
    return JobConfig(
        "Batch job",
        {
            "mail": {
                "source": Endpoint("imap", host="source.example.test", username="source"),
                "dest": Endpoint("imap", host="dest.example.test", username="destination"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(dry_run=dry_run, bulk_batch=batch),
    )


@pytest.mark.parametrize("completion_status", ["completed", "completed_with_errors"])
def test_editing_completed_bulk_dry_run_pauses_it_and_run_real_skips_it(tmp_path, completion_status):
    settings, store, manager, account_id = make_bulk_system(tmp_path)
    batch = "batch-token"
    config = JobConfig(
        "Bulk dry run",
        {
            "mail": {
                "source": Endpoint("imap", account_id=account_id, act_as="source@example.test"),
                "dest": Endpoint("imap", account_id=account_id, act_as="old@example.test"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(dry_run=True, bulk_batch=batch),
    )
    changed_job_id = manager.create_job(config)
    option_job_id = manager.create_job(config)
    store.update_job(changed_job_id, status=completion_status)
    store.update_job(option_job_id, status="completed")

    edited = manager._load_config(store.get_job(changed_job_id), resolve=False)
    edited.endpoints["mail"]["dest"].act_as = "new@example.test"
    manager.edit_job(changed_job_id, edited)

    option_edit = manager._load_config(store.get_job(option_job_id), resolve=False)
    option_edit.options.folder_map = {"INBOX": "Mail"}
    manager.edit_job(option_job_id, option_edit)

    changed = store.get_job(changed_job_id)
    assert changed["status"] == "paused"
    assert changed["message"] == "Settings changed since the dry run; run it again"
    assert store.get_job(option_job_id)["status"] == "completed"
    assert any(
        event["level"] == "info" and event["message"] == "Settings changed since the dry run; run it again"
        for event in store.get_events(changed_job_id)
    )

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(f"/jobs/bulk/{batch}/run-real")

    assert response.status_code == 200
    assert "Started 1 migration(s); skipped 1." in response.text
    assert store.get_job(changed_job_id)["status"] == "paused"
    assert store.get_job(option_job_id)["status"] == "queued"


def test_run_real_starts_only_successful_dry_runs_and_reports_skips(tmp_path):
    settings, store, manager, _account_id = make_bulk_system(tmp_path)
    batch = "batch-token"
    jobs = []
    for status, dry_run, last_error in (
        ("completed", True, None),
        ("failed", True, "failed"),
        ("completed_with_errors", True, None),
        ("running", True, None),
        ("queued", True, None),
        ("completed", False, None),
        ("completed", True, "prior error"),
    ):
        job_id = manager.create_job(manual_job_config(batch, dry_run))
        store.update_job(job_id, status=status, last_error=last_error)
        jobs.append(job_id)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(f"/jobs/bulk/{batch}/run-real")
        missing = client.get("/jobs/bulk/unknown")

    assert response.status_code == 200
    assert "Started 1 migration(s); skipped 6." in response.text
    assert missing.status_code == 404
    started = store.get_job(jobs[0])
    assert started["status"] == "queued"
    assert started["config"]["options"]["dry_run"] is False
    assert store.get_job(jobs[1])["config"]["options"]["dry_run"] is True
    assert store.get_job(jobs[5])["config"]["options"]["dry_run"] is False


def test_edit_preserves_bulk_batch(tmp_path):
    settings, store, manager, _account_id = make_bulk_system(tmp_path)
    config = manual_job_config("batch-kept", False)
    job_id = manager.create_job(config)
    store.update_job(job_id, status="completed")
    form = {
        "name": "Edited batch job",
        "mail_source_type": "imap",
        "mail_source_host": "source.example.test",
        "mail_source_username": "source",
        "mail_dest_type": "imap",
        "mail_dest_host": "dest.example.test",
        "mail_dest_username": "destination",
        "workers": "1",
        "dedup_scope": "folder",
        "full_check_hours": "24",
    }

    with TestClient(create_app(settings, store, manager), follow_redirects=False) as client:
        response = client.post(f"/jobs/{job_id}/edit", data=form)

    assert response.status_code == 303
    edited = manager._load_config(store.get_job(job_id), resolve=False)
    assert edited.options.bulk_batch == "batch-kept"
