import asyncio
import io
import json
import os
import time
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from emailsync import db
from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.dav.source import DavScope
from emailsync.db import Store
from emailsync.jobs.control import TaskResult
from emailsync.jobs.manager import (
    UPLOAD_GRACE_SECONDS,
    UPLOAD_SWEEP_INTERVAL_SECONDS,
    JobManager,
    ResetConfirmationRequired,
    merge_saved_settings,
)
from emailsync.mail.folders import Folder
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import (
    _config_to_values,
    _format_job,
    _safe_form_values,
    _staged_upload_path,
    create_app,
    templates,
)


class CompletedMigration:
    def __init__(self, store, job_id, *_args, **_kwargs):
        self.store = store
        self.job_id = job_id

    def run(self):
        return TaskResult("completed")


def make_manager(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    manager = JobManager(store, secretbox, settings, mail_factory=CompletedMigration)
    return settings, store, manager


def mail_config(password="super-secret"):
    return JobConfig(
        "Gmail migration",
        {
            "mail": {
                "source": Endpoint("gmail", host="imap.gmail.com", username="alice", password=password),
                "dest": Endpoint("jmap", url="https://mail.example.com", username="alice", password=password),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )


def config_with_contacts(password="super-secret", dry_run=False):
    config = mail_config(password)
    config.options.dry_run = dry_run
    config.endpoints["contacts"] = {
        "source": Endpoint("carddav", url="https://contacts.source", username="alice", password=password),
        "dest": Endpoint("carddav", url="https://contacts.dest", username="alice", password=password),
    }
    return config


def completed_job(manager, store, config):
    job_id = manager.create_job(config)
    store.update_job(job_id, status="completed")
    return job_id


def edit_form_data(**overrides):
    data = {
        "name": "Edited migration",
        "mail_source_type": "gmail",
        "mail_source_host": "imap.gmail.com",
        "mail_source_port": "993",
        "mail_source_security": "ssl",
        "mail_source_username": "alice",
        "mail_dest_type": "jmap",
        "mail_dest_url": "https://mail.example.com",
        "mail_dest_username": "alice",
        "workers": "4",
        "dedup_scope": "folder",
        "archive_target": "@archive",
        "sync_interval_minutes": "0",
        "full_check_hours": "24",
        "folder_map": "INBOX => Work",
        "skip_deleted": "on",
        "verify": "on",
        "sync_flags_labels": "on",
        "update_changed_items": "on",
    }
    data.update(overrides)
    return data


def test_options_default_state_sync_enabled_and_stale_removal_disabled():
    options = Options.from_dict({})

    assert options.proton_bridge_layout is False
    assert Options.from_dict({"proton_bridge_layout": True}).proton_bridge_layout is True
    assert options.graph_contact_photos is True
    assert options.graph_event_attachments is True
    assert options.sync_flags_labels is True
    assert options.remove_stale_labels is False
    assert options.update_changed_items is True
    assert options.two_way is False
    assert options.exclude_address_books == []
    assert options.address_book_map == {}
    assert options.exclude_calendars == []
    assert options.calendar_map == {}
    assert options.max_deletions == 50
    assert options.max_deletion_percent == 10
    assert options.full_check_hours == 24


def test_graph_contact_photos_option_persists_in_edit_values():
    config = config_with_contacts()
    config.options.graph_contact_photos = False
    public, _secrets = config.split()

    loaded = JobConfig.from_dict(public)

    assert loaded.options.graph_contact_photos is False
    assert _config_to_values(public)["graph_contact_photos"] == ""


def test_graph_event_attachments_option_persists_in_edit_values():
    config = config_with_contacts()
    config.options.graph_event_attachments = False
    public, _secrets = config.split()

    loaded = JobConfig.from_dict(public)

    assert loaded.options.graph_event_attachments is False
    assert _config_to_values(public)["graph_event_attachments"] == ""
    assert _safe_form_values({"graph_event_attachments": ""})["graph_event_attachments"] == ""


def test_settings_options_persist_in_edit_values():
    config = JobConfig(
        "Account settings",
        {
            "settings": {
                "source": Endpoint("managesieve", host="sieve.example.test", username="alice"),
                "dest": Endpoint("jmap", url="https://mail.example.test", username="alice"),
            }
        },
        Options(settings_filters=False, settings_vacation=True, settings_signatures=False),
    )
    public, _secrets = config.split()

    values = _config_to_values(public)

    assert values["settings_filters"] == ""
    assert values["settings_vacation"] == "on"
    assert values["settings_signatures"] == ""
    assert (
        _safe_form_values({"settings_options_present": "1", "settings_vacation": "on"})["settings_filters"]
        == ""
    )


def test_settings_form_creates_settings_endpoints_and_options(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        new_page = client.get("/jobs/new")
        bulk_page = client.get("/jobs/bulk")
        response = client.post(
            "/jobs",
            data={
                "name": "Account settings",
                "settings_source_type": "managesieve",
                "settings_source_host": "sieve.source.test",
                "settings_source_username": "alice",
                "settings_dest_type": "jmap",
                "settings_dest_url": "https://mail.destination.test",
                "settings_dest_username": "alice",
                "settings_options_present": "1",
                "settings_filters": "on",
                "settings_vacation": "on",
            },
            follow_redirects=False,
        )
        job_id = int(response.headers["location"].rsplit("/", 1)[1])
        store.reset_task(job_id, "settings", "pending")
        job_detail = client.get(f"/jobs/{job_id}")
        job_fragment = client.get("/jobs/fragment")
        initial_config = manager._load_config(store.get_job(job_id), resolve=False)
        store.update_job(job_id, status="completed")
        edit_page = client.get(f"/jobs/{job_id}/edit")
        edit_response = client.post(
            f"/jobs/{job_id}/edit",
            data={
                "name": "Account settings",
                "settings_source_type": "managesieve",
                "settings_source_host": "sieve.source.test",
                "settings_source_username": "alice",
                "settings_dest_type": "jmap",
                "settings_dest_url": "https://mail.destination.test",
                "settings_dest_username": "alice",
                "settings_options_present": "1",
                "settings_filters": "on",
                "settings_signatures": "on",
            },
            follow_redirects=False,
        )

    assert new_page.status_code == 200
    assert 'name="settings_source_type"' in new_page.text
    assert "Account settings" in new_page.text
    security = new_page.text.split('name="settings_source_security"', 1)[1].split("</select>", 1)[0]
    assert '<option value="starttls" selected>' in security
    assert "Use saved account security" not in new_page.text
    for page in (new_page, bulk_page):
        assert '<option value="managesieve"' in page.text
        assert '<option value="jmap"' in page.text
        assert '<option value="gmail_api"' in page.text
        assert 'name="settings_filters"' in page.text
    assert response.status_code == 303
    assert "ACCOUNT SETTINGS" in job_detail.text
    assert "Account settings" in job_fragment.text
    assert edit_page.status_code == 200
    assert 'name="settings_source_type"' in edit_page.text
    assert edit_response.status_code == 303

    job = store.get_job(job_id)
    config = initial_config
    source = config.endpoints["settings"]["source"]
    assert source.type == "managesieve"
    assert source.security == "starttls"
    assert source.effective_port() == 4190
    assert config.endpoints["settings"]["dest"].type == "jmap"
    assert config.options.settings_filters is True
    assert config.options.settings_vacation is True
    assert config.options.settings_signatures is False
    edited = manager._load_config(job, resolve=False)
    assert edited.endpoints["settings"]["source"].type == "managesieve"
    assert edited.endpoints["settings"]["dest"].type == "jmap"
    assert edited.options.settings_filters is True
    assert edited.options.settings_vacation is False
    assert edited.options.settings_signatures is True


def test_gmail_settings_endpoint_is_preserved_by_edit_form(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    account_id = store.create_account(
        "Google account",
        {
            "type": "google",
            "auth_method": "oauth",
            "issuer_url": "https://accounts.google.com",
            "scopes": "openid email",
        },
        manager.secretbox.encrypt({"token": "saved-token"}),
    )
    generic_account_id = store.create_account(
        "Generic account",
        {
            "type": "imap",
            "auth_method": "password",
            "username": "generic@example.test",
            "host": "imap.example.test",
        },
        manager.secretbox.encrypt({"password": "saved-password"}),
    )
    job_id = manager.create_job(
        JobConfig(
            "Gmail settings",
            {
                "settings": {
                    "source": Endpoint("gmail_api", account_id=account_id),
                    "dest": Endpoint("jmap", url="https://mail.example.test", username="bob"),
                }
            },
            Options(),
        )
    )
    store.update_job(job_id, status="completed")
    form = {
        "name": "Gmail settings",
        "settings_source_type": "gmail_api",
        "settings_source_account_id": str(account_id),
        "settings_source_host": "ignored.example.test",
        "settings_source_port": "14190",
        "settings_source_security": "none",
        "settings_source_username": "ignored-user",
        "settings_source_password": "ignored-password",
        "settings_source_token": "ignored-token",
        "settings_source_url": "https://ignored.example.test",
        "settings_source_insecure_tls": "on",
        "settings_dest_type": "jmap",
        "settings_dest_url": "https://mail.example.test",
        "settings_dest_username": "bob",
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        edit_page = client.get(f"/jobs/{job_id}/edit")
        response = client.post(f"/jobs/{job_id}/edit", data=form, follow_redirects=False)

    assert '<option value="gmail_api" selected>' in edit_page.text
    assert f'<option value="{account_id}"' in edit_page.text
    source_picker = edit_page.text.split('name="settings_source_account_id"', 1)[1].split("</select>", 1)[0]
    assert f'value="{generic_account_id}"' not in source_picker
    assert response.status_code == 303
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["settings"]["source"].type == "gmail_api"
    assert saved.endpoints["settings"]["source"].account_id == account_id
    assert saved.endpoints["settings"]["source"].host == ""
    assert saved.endpoints["settings"]["source"].port == 0
    assert saved.endpoints["settings"]["source"].username == ""
    assert saved.endpoints["settings"]["source"].password == ""
    assert saved.endpoints["settings"]["source"].token == ""
    assert saved.endpoints["settings"]["source"].url == ""
    assert saved.endpoints["settings"]["source"].insecure_tls is False


def test_graph_settings_endpoint_is_preserved_by_edit_form(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    microsoft_id = store.create_account(
        "Microsoft account",
        {
            "type": "microsoft",
            "auth_method": "oauth",
            "issuer_url": "https://login.microsoftonline.com/common/v2.0",
            "client_id": "test-client",
            "scopes": "openid email offline_access",
        },
        manager.secretbox.encrypt({"token": "saved-token"}),
    )
    google_id = store.create_account(
        "Google account",
        {
            "type": "google",
            "auth_method": "oauth",
            "issuer_url": "https://accounts.google.com",
            "scopes": "openid email",
        },
        manager.secretbox.encrypt({"token": "google-token"}),
    )
    job_id = manager.create_job(
        JobConfig(
            "Microsoft settings",
            {
                "settings": {
                    "source": Endpoint("graph_settings", account_id=microsoft_id),
                    "dest": Endpoint("graph_settings", account_id=microsoft_id),
                }
            },
            Options(),
        )
    )
    store.update_job(job_id, status="completed")
    form = {
        "name": "Microsoft settings",
        "settings_source_type": "graph_settings",
        "settings_source_account_id": str(microsoft_id),
        "settings_source_host": "ignored.example.test",
        "settings_source_port": "14190",
        "settings_source_username": "ignored-user",
        "settings_source_password": "ignored-password",
        "settings_source_url": "https://ignored.example.test",
        "settings_dest_type": "graph_settings",
        "settings_dest_account_id": str(microsoft_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        edit_page = client.get(f"/jobs/{job_id}/edit")
        response = client.post(f"/jobs/{job_id}/edit", data=form, follow_redirects=False)

    assert '<option value="graph_settings" selected>' in edit_page.text
    source_picker = edit_page.text.split('name="settings_source_account_id"', 1)[1].split("</select>", 1)[0]
    assert f'value="{microsoft_id}"' in source_picker
    assert f'value="{google_id}"' not in source_picker
    assert "Select a saved Microsoft account" in source_picker
    assert response.status_code == 303
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    source = saved.endpoints["settings"]["source"]
    assert source.type == "graph_settings"
    assert source.account_id == microsoft_id
    assert source.act_as == ""
    assert source.host == ""
    assert source.port == 0
    assert source.username == ""
    assert source.password == ""
    assert source.url == ""


def test_ews_settings_endpoint_is_preserved_by_edit_form(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    ews_id = store.create_account(
        "Exchange account",
        {
            "type": "ews",
            "auth_method": "password",
            "url": "https://exchange.example.test/EWS/Exchange.asmx",
            "username": "alice@example.test",
            "ews_auth": "basic",
        },
        manager.secretbox.encrypt({"password": "ews-password"}),
    )
    other_id = store.create_account(
        "Microsoft account",
        {
            "type": "microsoft",
            "auth_method": "oauth",
            "issuer_url": "https://login.microsoftonline.com/common/v2.0",
            "client_id": "test-client",
            "scopes": "openid email offline_access",
        },
        manager.secretbox.encrypt({"token": "saved-token"}),
    )
    job_id = manager.create_job(
        JobConfig(
            "Exchange settings",
            {
                "settings": {
                    "source": Endpoint("ews_settings", account_id=ews_id),
                    "dest": Endpoint("ews_settings", account_id=ews_id),
                }
            },
            Options(),
        )
    )
    store.update_job(job_id, status="completed")
    form = {
        "name": "Exchange settings",
        "settings_source_type": "ews_settings",
        "settings_source_account_id": str(ews_id),
        "settings_source_host": "ignored.example.test",
        "settings_source_port": "14190",
        "settings_source_username": "ignored-user",
        "settings_source_password": "ignored-password",
        "settings_source_url": "https://ignored.example.test",
        "settings_dest_type": "ews_settings",
        "settings_dest_account_id": str(ews_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        edit_page = client.get(f"/jobs/{job_id}/edit")
        response = client.post(f"/jobs/{job_id}/edit", data=form, follow_redirects=False)

    assert '<option value="ews_settings" selected>' in edit_page.text
    source_picker = edit_page.text.split('name="settings_source_account_id"', 1)[1].split("</select>", 1)[0]
    assert f'value="{ews_id}"' in source_picker
    assert f'value="{other_id}"' not in source_picker
    assert "Select a saved EWS account" in source_picker
    assert response.status_code == 303
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    source = saved.endpoints["settings"]["source"]
    assert source.type == "ews_settings"
    assert source.account_id == ews_id
    assert source.host == ""
    assert source.port == 0
    assert source.username == ""
    assert source.password == ""
    assert source.url == ""


def test_bulk_settings_endpoints_apply_mailbox_substitution(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    account_id = store.create_account(
        "Stalwart admin",
        {
            "type": "imap",
            "auth_method": "password",
            "admin_mode": "stalwart",
            "host": "mail.example.test",
            "url": "https://mail.example.test",
            "username": "admin@example.test",
            "security": "starttls",
        },
        manager.secretbox.encrypt({"password": "strong-password"}),
    )
    form = {
        "name": "Settings",
        "users": "alice@example.test -> bob@example.test",
        "settings_source_type": "managesieve",
        "settings_source_account_id": str(account_id),
        "settings_dest_type": "jmap",
        "settings_dest_account_id": str(account_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        created = client.post("/jobs/bulk", data={**form, "confirm": "1"}, follow_redirects=False)

    assert preview.status_code == 200
    assert "alice@example.test" in preview.text
    assert created.status_code == 303
    batch = created.headers["location"].rsplit("/", 1)[1]
    [job] = [job for job in store.list_jobs() if job["config"]["options"]["bulk_batch"] == batch]
    config = JobConfig.from_dict(job["config"])
    source = config.endpoints["settings"]["source"]
    destination = config.endpoints["settings"]["dest"]
    assert source.account_id == account_id
    assert source.act_as == "alice@example.test"
    assert destination.account_id == account_id
    assert destination.act_as == "bob@example.test"
    assert config.options.dry_run is True


def test_bulk_gmail_settings_endpoints_apply_workspace_mailbox_substitution(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    account_id = store.create_account(
        "Workspace",
        {
            "type": "google_workspace",
            "auth_method": "service_account",
            "admin_mode": "google",
            "account_email": "migration@example.test",
            "scopes": "https://www.googleapis.com/auth/gmail.settings.basic",
        },
        manager.secretbox.encrypt({"service_account_key": "test-key"}),
    )
    form = {
        "name": "Gmail settings",
        "users": "alice@example.test -> bob@example.test",
        "settings_source_type": "gmail_api",
        "settings_source_account_id": str(account_id),
        "settings_dest_type": "gmail_api",
        "settings_dest_account_id": str(account_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        created = client.post("/jobs/bulk", data={**form, "confirm": "1"}, follow_redirects=False)

    assert preview.status_code == 200
    assert created.status_code == 303
    batch = created.headers["location"].rsplit("/", 1)[1]
    [job] = [job for job in store.list_jobs() if job["config"]["options"]["bulk_batch"] == batch]
    config = JobConfig.from_dict(job["config"])
    source = config.endpoints["settings"]["source"]
    destination = config.endpoints["settings"]["dest"]
    assert source.type == "gmail_api"
    assert source.account_id == account_id
    assert source.act_as == "alice@example.test"
    assert destination.type == "gmail_api"
    assert destination.account_id == account_id
    assert destination.act_as == "bob@example.test"
    assert config.options.dry_run is True


def test_bulk_graph_settings_endpoints_use_mailboxes_for_app_only_accounts(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    account_id = store.create_account(
        "Microsoft app",
        {
            "type": "microsoft_app",
            "auth_method": "client_credentials",
            "admin_mode": "microsoft",
            "tenant": "tenant-id",
            "app_client_id": "app-id",
            "scopes": "https://graph.microsoft.com/.default",
        },
        manager.secretbox.encrypt({"app_client_secret": "test-secret"}),
    )
    form = {
        "name": "Microsoft settings",
        "users": "alice@example.test -> bob@example.test",
        "settings_source_type": "graph_settings",
        "settings_source_account_id": str(account_id),
        "settings_dest_type": "graph_settings",
        "settings_dest_account_id": str(account_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        created = client.post("/jobs/bulk", data={**form, "confirm": "1"}, follow_redirects=False)

    assert preview.status_code == 200
    assert created.status_code == 303
    batch = created.headers["location"].rsplit("/", 1)[1]
    [job] = [job for job in store.list_jobs() if job["config"]["options"]["bulk_batch"] == batch]
    config = JobConfig.from_dict(job["config"])
    source = config.endpoints["settings"]["source"]
    destination = config.endpoints["settings"]["dest"]
    assert source.type == "graph_settings"
    assert source.account_id == account_id
    assert source.act_as == "alice@example.test"
    assert destination.type == "graph_settings"
    assert destination.account_id == account_id
    assert destination.act_as == "bob@example.test"


def test_bulk_ews_settings_endpoints_use_mailboxes_for_saved_ews_admin(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    account_id = store.create_account(
        "EWS admin",
        {
            "type": "ews",
            "auth_method": "password",
            "admin_mode": "ews_impersonation",
            "url": "https://exchange.example.test/EWS/Exchange.asmx",
            "username": "admin@example.test",
            "ews_auth": "basic",
        },
        manager.secretbox.encrypt({"password": "ews-password"}),
    )
    form = {
        "name": "Exchange settings",
        "users": "alice@example.test -> bob@example.test",
        "settings_source_type": "ews_settings",
        "settings_source_account_id": str(account_id),
        "settings_dest_type": "ews_settings",
        "settings_dest_account_id": str(account_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        created = client.post("/jobs/bulk", data={**form, "confirm": "1"}, follow_redirects=False)

    assert preview.status_code == 200
    assert created.status_code == 303
    batch = created.headers["location"].rsplit("/", 1)[1]
    [job] = [job for job in store.list_jobs() if job["config"]["options"]["bulk_batch"] == batch]
    config = JobConfig.from_dict(job["config"])
    source = config.endpoints["settings"]["source"]
    destination = config.endpoints["settings"]["dest"]
    assert source.type == "ews_settings"
    assert source.account_id == account_id
    assert source.act_as == "alice@example.test"
    assert destination.type == "ews_settings"
    assert destination.account_id == account_id
    assert destination.act_as == "bob@example.test"


def test_bulk_graph_settings_rejects_delegated_accounts(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    account_id = store.create_account(
        "Microsoft",
        {
            "type": "microsoft",
            "auth_method": "oauth",
            "issuer_url": "https://login.microsoftonline.com/common/v2.0",
            "client_id": "test-client",
            "scopes": "openid email offline_access",
        },
        manager.secretbox.encrypt({"token": "saved-token"}),
    )
    form = {
        "name": "Microsoft settings",
        "users": "alice@example.test -> bob@example.test",
        "settings_source_type": "graph_settings",
        "settings_source_account_id": str(account_id),
        "settings_dest_type": "graph_settings",
        "settings_dest_account_id": str(account_id),
        "settings_options_present": "1",
        "settings_filters": "on",
        "settings_vacation": "on",
        "settings_signatures": "on",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post("/jobs/bulk", data=form)

    assert response.status_code == 422
    assert (
        "Bulk create: Microsoft 365 settings need an app-only account "
        "(each row is a different mailbox)." in response.text
    )
    assert store.list_jobs() == []


def test_two_way_option_validation_and_edit_values(tmp_path):
    config = mail_config()
    config.options.two_way = True
    assert any("sync interval greater than zero" in error for error in config.validate())
    config.options.sync_interval_minutes = 15
    config.endpoints["mail"]["source"] = Endpoint("file", files=["messages.mbox"])
    assert any("IMAP or Gmail mail source" in error for error in config.validate())

    config = mail_config()
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    config.options.max_deletions = 7
    config.options.max_deletion_percent = 25
    config.options.full_check_hours = 48
    values = _config_to_values(config.split()[0])
    assert values["two_way"] == "on"
    assert values["max_deletions"] == 7
    assert values["full_check_hours"] == 48
    assert values["max_deletion_percent"] == 25


def test_turning_off_two_way_clears_pairs_and_baseline(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    config = config_with_contacts()
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    job_id = completed_job(manager, store, config)
    store.pairs_put_many(
        job_id,
        [
            {
                "key": "mid:a",
                "state": "synced",
                "src_folders": ["INBOX"],
                "src_flags": [],
                "dst_folders": ["INBOX"],
                "dst_flags": [],
            }
        ],
    )
    store.update_job(job_id, twoway_baseline_at=time.time())
    store.reset_task(job_id, "contacts", "completed")
    store.set_task_baseline(job_id, "contacts", time.time())
    store.dav_pairs_put_many(
        job_id,
        "contacts",
        [
            {
                "key": "Default|person",
                "state": "synced",
                "src_hash": "source",
                "dst_hash": "destination",
            }
        ],
    )

    edited = manager._load_config(store.get_job(job_id), resolve=False)
    edited.options.two_way = False
    manager.edit_job(job_id, edited)

    assert store.pairs_get_all(job_id) == {}
    assert store.get_job(job_id)["twoway_baseline_at"] is None
    assert store.dav_pairs_get_all(job_id, "contacts") == {}
    assert store.get_task_baseline(job_id, "contacts") is None


def test_dav_endpoint_change_and_lost_two_way_capability_reset_pairs_without_ledger_rows(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    config = config_with_contacts()
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    job_id = completed_job(manager, store, config)
    store.reset_task(job_id, "contacts", "completed")
    store.set_task_baseline(job_id, "contacts", time.time())
    store.dav_pairs_put_many(
        job_id,
        "contacts",
        [
            {
                "key": "Default|person",
                "state": "synced",
                "src_hash": "source",
                "dst_hash": "destination",
            }
        ],
    )

    edited = manager._load_config(store.get_job(job_id), resolve=False)
    edited.endpoints["contacts"]["dest"] = Endpoint(
        "jmap", url="https://contacts.dest", username="alice", password="super-secret"
    )
    manager.edit_job(job_id, edited)

    assert store.dav_pairs_get_all(job_id, "contacts") == {}
    assert store.get_task_baseline(job_id, "contacts") is None


def test_deletion_review_apply_and_discard_routes(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    apply_id = completed_job(manager, store, mail_config())
    store.update_job(
        apply_id,
        status="paused",
        pending_deletions=json.dumps([{"key": "mid:apply", "side": "destination", "folder": "INBOX"}]),
    )
    discard_id = completed_job(manager, store, mail_config())
    store.update_job(
        discard_id,
        status="paused",
        pending_deletions=json.dumps([{"key": "mid:discard", "side": "destination", "folder": "INBOX"}]),
    )
    store.pairs_put_many(
        discard_id,
        [
            {
                "key": "mid:discard",
                "state": "synced",
                "src_folders": ["INBOX"],
                "src_flags": [],
                "dst_folders": ["INBOX"],
                "dst_flags": [],
            }
        ],
    )

    with TestClient(create_app(_settings, store, manager)) as client:
        assert "Deletions waiting for review" in client.get(f"/jobs/{apply_id}/fragment").text
        discard_fragment = client.get(f"/jobs/{discard_id}/fragment").text
        assert "Keep messages where they are" in discard_fragment
        assert "They won't be deleted on the other side." in discard_fragment
        applied = client.post(f"/jobs/{apply_id}/deletions/apply", follow_redirects=False)
        discarded = client.post(f"/jobs/{discard_id}/deletions/discard", follow_redirects=False)

    assert applied.status_code == 303
    assert store.get_job(apply_id)["approved_deletions"] == [
        {"kind": "mail", "key": "mid:apply", "side": "destination"}
    ]
    assert store.get_job(apply_id)["pending_deletions"] == []
    assert discarded.status_code == 303
    assert store.pairs_get_all(discard_id)["mid:discard"]["state"] == "ignored"
    assert store.get_job(discard_id)["pending_deletions"] == []


def test_mixed_deletion_review_and_saved_dav_download(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    active_config = config_with_contacts()
    active_config.options.two_way = True
    active_config.options.sync_interval_minutes = 15
    apply_id = completed_job(manager, store, active_config)
    store.reset_task(apply_id, "contacts", "completed")
    store.dav_pairs_put_many(
        apply_id,
        "contacts",
        [
            {
                "key": "Default|person",
                "state": "synced",
                "src_hash": "source",
                "dst_hash": "destination",
            }
        ],
    )
    store.pairs_put_many(
        apply_id,
        [
            {
                "key": "mid:mail",
                "state": "synced",
                "src_folders": ["INBOX"],
                "src_flags": [],
                "dst_folders": ["INBOX"],
                "dst_flags": [],
            }
        ],
    )
    store.set_pending_deletions(apply_id, "mail", [{"key": "mid:mail", "side": "destination"}])
    store.set_pending_deletions(
        apply_id, "contacts", [{"key": "Default|person", "side": "source", "folder": "Default"}]
    )
    store.dav_deleted_add(apply_id, "contacts", "Default|old-person", "source", "Default", b"saved vCard")

    discard_id = completed_job(manager, store, config_with_contacts())
    store.reset_task(discard_id, "contacts", "completed")
    store.dav_pairs_put_many(
        discard_id,
        "contacts",
        [
            {
                "key": "Default|person",
                "state": "synced",
                "src_hash": "source",
                "dst_hash": "destination",
            }
        ],
    )
    store.pairs_put_many(
        discard_id,
        [
            {
                "key": "mid:discard",
                "state": "synced",
                "src_folders": ["INBOX"],
                "src_flags": [],
                "dst_folders": ["INBOX"],
                "dst_flags": [],
            }
        ],
    )
    store.set_pending_deletions(discard_id, "mail", [{"key": "mid:discard", "side": "destination"}])
    store.set_pending_deletions(discard_id, "contacts", [{"key": "Default|person", "side": "destination"}])

    with TestClient(create_app(settings, store, manager)) as client:
        fragment = client.get(f"/jobs/{apply_id}/fragment")
        assert "CONTACTS" in fragment.text
        assert "MAIL" in fragment.text
        assert "deleted contact(s)" in fragment.text
        assert "Two-way sync applies to mail, contacts" in fragment.text
        assert "Copied back" in fragment.text
        assert "Deleted" in fragment.text
        download = client.get(f"/jobs/{apply_id}/deleted/contacts")
        assert download.status_code == 200
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            [filename] = archive.namelist()
            assert filename.endswith(".vcf")
            assert archive.read(filename) == b"saved vCard"
        assert client.get(f"/jobs/{apply_id}/deleted/calendars").status_code == 404
        applied = client.post(f"/jobs/{apply_id}/deletions/apply", follow_redirects=False)
        discarded = client.post(f"/jobs/{discard_id}/deletions/discard", follow_redirects=False)

    assert applied.status_code == 303
    assert store.get_approved(apply_id, "mail") == {("mid:mail", "destination")}
    assert store.get_approved(apply_id, "contacts") == {("Default|person", "source")}
    assert store.get_pending_deletions(apply_id) == []
    assert discarded.status_code == 303
    assert store.dav_pairs_get_all(discard_id, "contacts")["Default|person"]["state"] == "ignored"
    assert store.pairs_get_all(discard_id)["mid:discard"]["state"] == "ignored"
    assert store.get_pending_deletions(discard_id) == []


def test_job_manager_encrypts_credentials_and_runs_queued_jobs(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = manager.create_job(mail_config())
    row = store.get_job(job_id)
    assert "super-secret" not in str(row["config"])
    assert row["secrets_enc"]
    manager._schedule_once()
    deadline = time.time() + 3
    while time.time() < deadline and store.get_job(job_id)["status"] == "queued":
        time.sleep(0.02)
    assert store.get_job(job_id)["status"] == "completed"
    assert manager.api_job(job_id)["config"]["endpoints"]["mail"]["source"].get("password") is None


def test_job_manager_dispatches_settings_migration(monkeypatch, tmp_path):
    captured = {}

    class FakeSettingsMigration:
        def __init__(self, store, job_id, config, control, log=None):
            captured.update(store=store, job_id=job_id, config=config, control=control, log=log)

    monkeypatch.setattr("emailsync.jobs.manager.SettingsMigration", FakeSettingsMigration)
    _settings, store, manager = make_manager(tmp_path)
    config = JobConfig(
        "Account settings",
        {
            "settings": {
                "source": Endpoint("managesieve", host="sieve.example.test", username="alice"),
                "dest": Endpoint("jmap", url="https://mail.example.test", username="alice"),
            }
        },
        Options(),
    )
    control = object()

    migration = manager._migration(42, "settings", config, control)

    assert isinstance(migration, FakeSettingsMigration)
    assert captured["store"] is store
    assert captured["job_id"] == 42
    assert captured["config"] is config
    assert captured["control"] is control
    assert callable(captured["log"])


def test_edit_job_refuses_queued_or_running_jobs(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = manager.create_job(mail_config())
    config = mail_config()

    for status in ("queued", "running"):
        store.update_job(job_id, status=status)
        with pytest.raises(ValueError, match="Pause the migration or wait for it to finish"):
            manager.edit_job(job_id, config)

    class LiveThread:
        def is_alive(self):
            return True

    store.update_job(job_id, status="completed")
    manager._threads[job_id] = LiveThread()
    with pytest.raises(ValueError, match="Pause the migration or wait for it to finish"):
        manager.edit_job(job_id, config)


def test_edit_job_keeps_blank_password_for_same_server_and_rejects_changed_server(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())

    assert manager.edit_job(job_id, mail_config(password="")) == []
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["mail"]["source"].password == "super-secret"
    assert saved.endpoints["mail"]["dest"].password == "super-secret"

    changed = mail_config(password="")
    changed.endpoints["mail"]["source"].host = "different.example"
    with pytest.raises(
        ValueError,
        match="enter the password again because the server, username or connection security changed",
    ):
        manager.edit_job(job_id, changed)


def test_options_only_edit_keeps_ledger(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    store.ledger_mark(job_id, "mail", "message-1", db.DONE)

    changed = manager._load_config(store.get_job(job_id), resolve=False)
    changed.options.dry_run = True
    changed.options.folder_map = {"INBOX": "Work"}

    assert manager.edit_job(job_id, changed) == []
    assert store.ledger_counts(job_id, "mail") == {db.DONE: 1}


def test_mbox_file_set_resets_ledger_but_name_edit_does_not(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    config = JobConfig(
        "Takeout migration",
        {
            "mail": {
                "source": Endpoint("mbox", files=["/imports/part_2.mbox", "/imports/part_1.mbox"]),
                "dest": Endpoint(
                    "imap",
                    host="destination.example.test",
                    username="alice",
                    password="super-secret",
                ),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )
    job_id = completed_job(manager, store, config)
    store.ledger_mark(job_id, "mail", "message-1", db.DONE)

    renamed = manager._load_config(store.get_job(job_id), resolve=False)
    renamed.name = "Renamed Takeout"
    manager.edit_job(job_id, renamed)
    assert store.ledger_counts(job_id, "mail") == {db.DONE: 1}

    changed_files = manager._load_config(store.get_job(job_id), resolve=False)
    changed_files.endpoints["mail"]["source"].files = [
        "/imports/part_1.mbox",
        "/imports/part_3.mbox",
    ]
    assert manager.edit_job(job_id, changed_files, confirm_reset=True) == ["mail"]
    assert store.ledger_counts(job_id, "mail") == {}


def test_edit_job_requires_confirmation_and_resets_only_changed_kind(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, config_with_contacts())
    store.ledger_mark(job_id, "mail", "message-1", db.DONE)
    store.ledger_mark(job_id, "contacts", "contact-1", db.SKIPPED)
    changed = manager._load_config(store.get_job(job_id), resolve=False)
    changed.endpoints["mail"]["dest"].url = "https://other.example"
    changed.endpoints["mail"]["dest"].password = "new-secret"

    with pytest.raises(ResetConfirmationRequired) as error:
        manager.edit_job(job_id, changed)
    assert error.value.kinds == ["mail"]
    assert store.ledger_counts(job_id, "mail") == {db.DONE: 1}

    assert manager.edit_job(job_id, changed, confirm_reset=True) == ["mail"]
    assert store.ledger_counts(job_id, "mail") == {}
    assert store.ledger_counts(job_id, "contacts") == {db.SKIPPED: 1}
    assert any(
        event["message"] == "Copy records for mail cleared because its source or destination changed"
        for event in store.get_events(job_id)
    )


def test_edit_mail_username_resets_inherited_dav_pairs_and_baseline(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    config = config_with_contacts("mail-old")
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    job_id = completed_job(manager, store, config)
    store.dav_pairs_put_many(
        job_id,
        "contacts",
        [
            {
                "key": "Default|person",
                "state": "synced",
                "src_hash": "source",
                "dst_hash": "destination",
            }
        ],
    )
    store.set_task_baseline(job_id, "contacts", 1234.0)

    changed = manager._load_config(store.get_job(job_id), resolve=False)
    changed.endpoints["mail"]["dest"].username = "bob"
    changed.endpoints["contacts"]["dest"].password = ""

    assert manager.edit_job(job_id, changed) == []

    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["contacts"]["dest"].username == "bob"
    assert store.dav_pairs_get_all(job_id, "contacts") == {}
    assert store.get_task_baseline(job_id, "contacts") is None


def test_edit_file_endpoint_keeps_or_replaces_uploads_safely(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    old_dir = settings.uploads_dir / "old"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "contacts.vcf"
    old_file.write_text("old")
    config = JobConfig(
        "File migration",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("file", files=[str(old_file)]),
                "dest": Endpoint("carddav", url="https://contacts.dest", username="alice", password="secret"),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )
    job_id = completed_job(manager, store, config)

    without_upload = manager._load_config(store.get_job(job_id), resolve=False)
    without_upload.endpoints["contacts"]["source"].files = []
    manager.edit_job(job_id, without_upload)
    assert old_file.exists()
    assert manager._load_config(store.get_job(job_id), resolve=False).endpoints["contacts"][
        "source"
    ].files == [str(old_file)]

    new_dir = settings.uploads_dir / "new"
    new_dir.mkdir(parents=True)
    new_file = new_dir / "replacement.vcf"
    new_file.write_text("new")
    replacement = manager._load_config(store.get_job(job_id), resolve=False)
    replacement.endpoints["contacts"]["source"].files = [str(new_file)]
    manager.edit_job(job_id, replacement)
    assert not old_dir.exists()
    assert new_file.exists()


def test_editing_and_deleting_clone_preserves_original_uploads(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    old_dir = settings.uploads_dir / "shared"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "contacts.vcf"
    old_file.write_text("original")
    config = JobConfig(
        "File migration",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("file", files=[str(old_file)]),
                "dest": Endpoint("carddav", url="https://contacts.dest", username="alice", password="secret"),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )
    original_id = completed_job(manager, store, config)
    clone_id = manager.clone(original_id)
    store.update_job(clone_id, status="paused")

    new_dir = settings.uploads_dir / "clone"
    new_dir.mkdir(parents=True)
    new_file = new_dir / "replacement.vcf"
    new_file.write_text("clone")
    clone_config = manager._load_config(store.get_job(clone_id), resolve=False)
    clone_config.endpoints["contacts"]["source"].files = [str(new_file)]
    manager.edit_job(clone_id, clone_config)

    assert old_file.exists()
    assert new_file.exists()
    assert manager.delete(clone_id)
    assert old_file.exists()
    assert not new_dir.exists()


def test_run_for_real_flips_dry_run_and_queues_job(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    stored = store.get_job(job_id)
    stored["config"]["options"]["dry_run"] = True
    store.update_job(job_id, config=stored["config"])
    secrets_enc = stored["secrets_enc"]

    assert manager.run_for_real(job_id)
    assert store.get_job(job_id)["status"] == "queued"
    assert store.get_job(job_id)["config"]["options"]["dry_run"] is False
    assert store.get_job(job_id)["secrets_enc"] == secrets_enc
    assert any(event["message"] == "Dry run turned off" for event in store.get_events(job_id))

    other = completed_job(manager, store, mail_config())
    with pytest.raises(ValueError, match="not a dry run"):
        manager.run_for_real(other)


def _calendar_draft_form(**overrides):
    values = {
        "name": "Calendar draft",
        "calendars_source_type": "file",
        "calendars_dest_type": "caldav",
        "calendars_dest_url": "https://calendar.example.test",
        "calendars_dest_username": "alice",
        "workers": "4",
        "full_check_hours": "24",
        "sync_interval_minutes": "0",
    }
    values.update(overrides)
    return values


def test_draft_ignores_staged_files_after_switching_to_caldav(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    form = _calendar_draft_form(
        calendars_source_type="caldav",
        calendars_source_url="https://calendar.source.test",
        calendars_source_staged_files="expired/invalid.ics",
        draft="1",
    )

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post("/jobs", data=form, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith("?saved=1")
    job_id = int(response.headers["location"].split("/")[2])
    source = store.get_job(job_id)["config"]["endpoints"]["calendars"]["source"]
    assert source["type"] == "caldav"
    assert source.get("files", []) == []


def test_draft_create_edit_resume_and_scheduler_validation(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        created = client.post(
            "/jobs",
            data=_calendar_draft_form(draft="1"),
            follow_redirects=False,
        )
        assert created.status_code == 303
        assert created.headers["location"].endswith("/edit?saved=1")
        job_id = int(created.headers["location"].split("/")[-2])
        assert store.get_job(job_id)["status"] == "not_started"

        edit_page = client.get(created.headers["location"])
        assert "Draft saved. It won't run until you start it." in edit_page.text
        assert "Save draft" in edit_page.text
        assert "Save and start" in edit_page.text
        assert "Calendar draft" in edit_page.text

        saved = client.post(
            f"/jobs/{job_id}/edit",
            data=_calendar_draft_form(name="Updated calendar draft"),
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert saved.headers["location"] == f"/jobs/{job_id}/edit?saved=1"
        assert store.get_job(job_id)["status"] == "not_started"
        assert store.get_job(job_id)["name"] == "Updated calendar draft"

        store.update_job(job_id, next_run_at=time.time() - 1)
        manager._schedule_once()
        assert store.get_job(job_id)["status"] == "not_started"
        assert not manager._threads

        resume = client.post(f"/jobs/{job_id}/resume")
        assert resume.status_code == 422
        assert "Calendars source: upload at least one file." in resume.text
        assert store.get_job(job_id)["status"] == "not_started"


def test_draft_requires_name_and_save_and_start_validates_before_queueing(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        missing_name = client.post("/jobs", data={"draft": "1"}, follow_redirects=False)
        assert missing_name.status_code == 422
        assert "Name is required." in missing_name.text

        created = client.post(
            "/jobs",
            data=_calendar_draft_form(draft="1"),
            follow_redirects=False,
        )
        job_id = int(created.headers["location"].split("/")[-2])
        save_and_start = client.post(
            f"/jobs/{job_id}/edit",
            data=_calendar_draft_form(name="Saved incomplete draft", then_run="1"),
            follow_redirects=False,
        )
        assert save_and_start.status_code == 422
        assert "Calendars source: upload at least one file." in save_and_start.text
        saved = store.get_job(job_id)
        assert saved["status"] == "not_started"
        assert saved["name"] == "Saved incomplete draft"
        assert saved["config"]["endpoints"]["calendars"]["source"]["type"] == "file"

        complete_id = manager.create_job(mail_config(), draft=True)
        queued = client.post(
            f"/jobs/{complete_id}/edit",
            data=edit_form_data(then_run="1"),
            follow_redirects=False,
        )
        assert queued.status_code == 303
        assert store.get_job(complete_id)["status"] == "queued"


def test_draft_confirmed_edit_resume_failure_renders_saved_configuration(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    config = config_with_contacts()
    job_id = manager.create_job(config, draft=True)
    store.ledger_mark(job_id, "contacts", "existing-contact", db.DONE)

    form = edit_form_data(
        contacts_source_type="file",
        contacts_dest_type="carddav",
        contacts_dest_url="https://contacts.dest",
        contacts_dest_username="alice",
        then_run="1",
    )
    with TestClient(create_app(settings, store, manager)) as client:
        confirm_page = client.post(f"/jobs/{job_id}/edit", data=form)
        assert confirm_page.status_code == 200
        token = confirm_page.text.split('name="token" value="', 1)[1].split('"', 1)[0]
        confirmed = client.post(
            f"/jobs/{job_id}/edit/confirm",
            data={"token": token},
            follow_redirects=False,
        )

    assert confirmed.status_code == 422
    assert "Contacts source: upload at least one file." in confirmed.text
    saved = store.get_job(job_id)
    assert saved["status"] == "not_started"
    assert saved["config"]["endpoints"]["contacts"]["source"]["type"] == "file"


def test_run_for_real_validates_incomplete_draft_and_clone_remains_draft(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    config = JobConfig(
        "Incomplete dry run draft",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {"source": None, "dest": None},
            "calendars": {
                "source": Endpoint("file"),
                "dest": Endpoint("caldav", url="https://calendar.example.test", username="alice"),
            },
        },
        Options(dry_run=True),
    )
    job_id = manager.create_job(config, draft=True)

    with pytest.raises(ValueError, match="Calendars source: upload at least one file"):
        manager.run_for_real(job_id)
    assert store.get_job(job_id)["status"] == "not_started"

    clone_id = manager.clone(job_id)
    assert store.get_job(clone_id)["status"] == "not_started"


def test_normal_job_creation_still_queues(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post("/jobs", data=edit_form_data(), follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/jobs/")
    assert store.get_job(int(response.headers["location"].rsplit("/", 1)[1]))["status"] == "queued"


def _calendar_takeout_archive():
    content = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        b"UID:event-1\r\nDTSTART:20260101T000000Z\r\nSUMMARY:New year\r\n"
        b"END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("Takeout/Calendar/Personal.ics", content)
    return archive.getvalue()


def test_api_uploads_takeout_calendar_and_contact_files_for_collection_picker(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    contact = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:Alice\r\nEND:VCARD\r\n"

    with TestClient(create_app(settings, store, manager)) as client:
        calendar_upload = client.post(
            "/api/uploads",
            data={"kind": "calendars", "side": "source"},
            files={"files": ("calendar-export.zip", _calendar_takeout_archive(), "application/zip")},
        )
        assert calendar_upload.status_code == 200
        calendar_id = calendar_upload.json()["files"][0]["id"]
        calendars = client.post(
            "/api/collections",
            json={
                "kind": "calendars",
                "source": {"type": "file", "staged_files": [calendar_id]},
            },
        )

        contact_upload = client.post(
            "/api/uploads",
            data={"kind": "contacts", "side": "source"},
            files={"files": ("people.vcf", contact, "text/vcard")},
        )
        assert contact_upload.status_code == 200
        contact_id = contact_upload.json()["files"][0]["id"]
        contacts = client.post(
            "/api/collections",
            json={
                "kind": "contacts",
                "source": {"type": "file", "staged_files": [contact_id]},
            },
        )

    assert calendars.json()["ok"] is True
    assert [row["name"] for row in calendars.json()["rows"]] == ["Personal"]
    assert contacts.json()["ok"] is True
    assert [row["name"] for row in contacts.json()["rows"]] == ["people"]


def test_api_upload_rejects_invalid_kind_side_suffix_and_oversize(tmp_path):
    settings = Settings(tmp_path / "data", "test-key", 2, True, "INFO", max_upload_bytes=3)
    store = Store(settings.db_path)
    manager = JobManager(
        store,
        SecretBox.from_settings(settings.secret_key, settings.data_dir),
        settings,
    )
    manager._scheduler_loop = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        bad_kind = client.post(
            "/api/uploads",
            data={"kind": "settings", "side": "source"},
            files={"files": ("mail.mbox", b"abc", "application/octet-stream")},
        )
        bad_side = client.post(
            "/api/uploads",
            data={"kind": "mail", "side": "dest"},
            files={"files": ("mail.mbox", b"abc", "application/octet-stream")},
        )
        bad_suffix = client.post(
            "/api/uploads",
            data={"kind": "mail", "side": "source"},
            files={"files": ("notes.txt", b"abc", "text/plain")},
        )
        too_large = client.post(
            "/api/uploads",
            data={"kind": "mail", "side": "source"},
            files={"files": ("mail.mbox", b"abcd", "application/octet-stream")},
        )

    assert bad_kind.status_code == 400
    assert bad_side.status_code == 400
    assert bad_suffix.status_code == 400
    assert too_large.status_code == 413
    assert not settings.uploads_dir.exists() or not any(settings.uploads_dir.iterdir())


def test_staged_upload_ids_are_confined_and_job_edit_replaces_calendar_files(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    form = {
        "name": "Calendar upload",
        "calendars_source_type": "file",
        "calendars_dest_type": "caldav",
        "calendars_dest_url": "https://calendar.example.test",
        "calendars_dest_username": "alice",
    }
    with TestClient(create_app(settings, store, manager)) as client:
        for invalid_id in ("../x", str(settings.uploads_dir / "outside.ics"), f"{'0' * 36}/missing.ics"):
            rejected = client.post(
                "/api/collections",
                json={
                    "kind": "calendars",
                    "source": {"type": "file", "staged_files": [invalid_id]},
                },
            )
            assert rejected.json()["ok"] is False
            assert "expired or is invalid" in rejected.json()["detail"]

        first_upload = client.post(
            "/api/uploads",
            data={"kind": "calendars", "side": "source"},
            files={"files": ("first.ics", b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", "text/calendar")},
        )
        first_id = first_upload.json()["files"][0]["id"]
        created = client.post(
            "/jobs",
            data={**form, "calendars_source_staged_files": first_id},
            follow_redirects=False,
        )
        assert created.status_code == 303
        job_id = int(created.headers["location"].rsplit("/", 1)[1])
        first_path = store.get_job(job_id)["config"]["endpoints"]["calendars"]["source"]["files"][0]
        assert Path(first_path).is_file()

        store.update_job(job_id, status="completed")
        saved_without_reupload = client.post(
            f"/jobs/{job_id}/edit",
            data=form,
            follow_redirects=False,
        )
        assert saved_without_reupload.status_code == 303
        assert store.get_job(job_id)["config"]["endpoints"]["calendars"]["source"]["files"] == [first_path]

        second_upload = client.post(
            "/api/uploads",
            data={"kind": "calendars", "side": "source"},
            files={"files": ("second.ics", b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", "text/calendar")},
        )
        second_id = second_upload.json()["files"][0]["id"]
        replaced = client.post(
            f"/jobs/{job_id}/edit",
            data={**form, "calendars_source_staged_files": second_id},
            follow_redirects=False,
        )

    assert replaced.status_code == 303
    second_path = store.get_job(job_id)["config"]["endpoints"]["calendars"]["source"]["files"][0]
    assert Path(second_path).name == "second.ics"
    assert Path(second_path).is_file()
    assert not Path(first_path).exists()


def test_resolving_old_staged_upload_refreshes_sweep_grace_period(tmp_path):
    settings, _store, manager = make_manager(tmp_path)
    upload_dir = settings.uploads_dir / "00000000-0000-0000-0000-000000000001"
    upload_dir.mkdir(parents=True)
    path = upload_dir / "calendar.ics"
    path.write_bytes(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
    old = time.time() - 25 * 60 * 60
    os.utime(upload_dir, (old, old))

    resolved = _staged_upload_path(
        settings.uploads_dir,
        "00000000-0000-0000-0000-000000000001/calendar.ics",
        (".ics",),
    )
    manager._sweep_upload_dirs()

    assert resolved == path.resolve()
    assert upload_dir.is_dir()


def test_staged_upload_is_invalid_when_refresh_mtime_fails(tmp_path, monkeypatch):
    settings, _store, _manager = make_manager(tmp_path)
    upload_dir = settings.uploads_dir / "00000000-0000-0000-0000-000000000001"
    upload_dir.mkdir(parents=True)
    (upload_dir / "calendar.ics").write_bytes(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")

    def fail_utime(*_args, **_kwargs):
        raise OSError("filesystem error")

    monkeypatch.setattr("emailsync.web.app.os.utime", fail_utime)

    with pytest.raises(ValueError, match="expired or is invalid"):
        _staged_upload_path(
            settings.uploads_dir,
            "00000000-0000-0000-0000-000000000001/calendar.ics",
            (".ics",),
        )


def test_staged_mbox_file_overrides_saved_files_for_folder_picker(tmp_path, monkeypatch):
    captured = []

    class FakeMboxSource:
        def __init__(self, endpoint, *_args, **_kwargs):
            captured.append(endpoint.files)

        def labels(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeMboxSource)
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    old_path = settings.uploads_dir / "old" / "old.mbox"
    old_path.parent.mkdir(parents=True)
    old_path.write_bytes(b"old")
    config = JobConfig(
        "Saved Mbox",
        {
            "mail": {
                "source": Endpoint("mbox", files=[str(old_path)]),
                "dest": Endpoint("imap", host="mail.example.test", username="alice"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    job_id = manager.create_job(config)
    store.update_job(job_id, status="completed")

    with TestClient(create_app(settings, store, manager)) as client:
        uploaded = client.post(
            "/api/uploads",
            data={"kind": "mail", "side": "source"},
            files={"files": ("new.mbox", b"new", "application/mbox")},
        )
        staged_id = uploaded.json()["files"][0]["id"]
        result = client.post(
            "/api/folders",
            json={
                "job_id": job_id,
                "source": {"type": "mbox", "staged_files": [staged_id]},
            },
        )

    assert result.json()["ok"] is True
    assert captured == [[str(settings.uploads_dir / staged_id)]]


def test_upload_sweep_removes_only_old_unreferenced_directories(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    old_dir = settings.uploads_dir / "old-orphan"
    recent_dir = settings.uploads_dir / "recent-orphan"
    referenced_dir = settings.uploads_dir / "old-referenced"
    for directory in (old_dir, recent_dir, referenced_dir):
        directory.mkdir(parents=True)
        (directory / "contacts.vcf").write_text("contact")
    now = time.time()
    old = now - UPLOAD_GRACE_SECONDS - 1
    os.utime(old_dir, (old, old))
    os.utime(referenced_dir, (old, old))

    config = config_with_contacts()
    config.endpoints["contacts"]["source"] = Endpoint("file", files=[str(referenced_dir / "contacts.vcf")])
    completed_job(manager, store, config)

    manager._sweep_upload_dirs()

    assert not old_dir.exists()
    assert recent_dir.exists()
    assert referenced_dir.exists()


def test_upload_sweep_scheduler_runs_at_most_hourly(tmp_path):
    _settings, _store, manager = make_manager(tmp_path)
    sweeps = []
    manager._sweep_upload_dirs = lambda: sweeps.append(True)
    manager._last_upload_sweep = time.time() - UPLOAD_SWEEP_INTERVAL_SECONDS

    manager._sweep_upload_dirs_if_due()
    manager._sweep_upload_dirs_if_due()

    assert sweeps == [True]


def test_startup_recovery_marks_jobs_interrupted_when_auto_resume_disabled(tmp_path):
    settings, store, _manager = make_manager(tmp_path)
    settings = Settings(tmp_path, "test-key", 2, False, "INFO")
    manager = JobManager(store, SecretBox.from_settings(settings.secret_key, settings.data_dir), settings)
    job_id = store.create_job("job", {}, None, status="running")
    manager.start()
    manager.stop()
    assert store.get_job(job_id)["status"] == "interrupted"
    assert store.get_events(job_id)[0]["message"] == "Interrupted by application restart"


def test_startup_auto_resume_and_due_sync_schedule_jobs(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = store.create_job("job", {}, None, status="running")
    manager._scheduler_loop = lambda: None
    manager.start()
    manager.stop()
    assert store.get_job(job_id)["status"] == "queued"
    assert any(event["message"] == "Resuming after restart" for event in store.get_events(job_id))

    job_id = manager.create_job(mail_config())
    store.update_job(job_id, status="completed", next_run_at=time.time() - 1)
    manager._schedule_once()
    deadline = time.time() + 3
    while time.time() < deadline and store.get_job(job_id)["status"] not in ("completed", "failed"):
        time.sleep(0.02)
    assert store.get_job(job_id)["status"] == "completed"
    assert any(event["message"] == "Scheduled sync run queued" for event in store.get_events(job_id))


def test_startup_removes_orphan_upload_dirs_and_keeps_referenced_dirs(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    upload_root = settings.uploads_dir
    upload_root.mkdir(parents=True, exist_ok=True)
    referenced_dir = upload_root / "referenced"
    referenced_dir.mkdir()
    referenced_file = referenced_dir / "people.vcf"
    referenced_file.write_text("people")
    orphan_dir = upload_root / "orphan"
    orphan_dir.mkdir()
    old = time.time() - UPLOAD_GRACE_SECONDS - 1
    os.utime(orphan_dir, (old, old))
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep.txt"
    outside_file.write_text("outside")
    outside_link = upload_root / "outside-link"
    outside_link.symlink_to(outside_dir, target_is_directory=True)
    config = config_with_contacts()
    config.endpoints["contacts"]["source"] = Endpoint("file", files=[str(referenced_file)])
    completed_job(manager, store, config)
    manager._scheduler_loop = lambda: None

    manager.start()
    manager.stop()

    assert referenced_dir.exists()
    assert referenced_file.exists()
    assert not orphan_dir.exists()
    assert outside_file.exists()
    assert outside_link.is_symlink()


def test_web_dashboard_detail_validation_and_secret_redaction(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        form = client.get("/jobs/new")
        assert form.status_code == 200
        assert 'name="sync_flags_labels" checked' in form.text
        assert 'name="update_changed_items" checked' in form.text
        assert 'name="full_check_hours"' in form.text
        assert (
            "Repeat runs only read what changed; a full check re-reads everything to catch changes a server didn't report."
            in form.text
        )
        assert 'name="remove_stale_labels" checked' not in form.text
        assert 'name="two_way" checked' not in form.text
        assert "data-graph-contact-photos hidden" in form.text
        assert 'name="graph_contact_photos" checked' in form.text
        assert "data-graph-event-attachments hidden" in form.text
        assert 'name="graph_event_attachments" checked' in form.text
        assert "downloads on event writes" in form.text
        assert (
            "Keeps eligible mail, contacts, and calendars synchronized; "
            "large deletion changes pause for review."
        ) in form.text
        assert "Pause if more than this many items would be deleted or moved to Trash" in form.text
        assert (
            "Pause if more than this percent of a folder or collection would be deleted or moved to Trash"
        ) in form.text
        mail_source = form.text.split('name="mail_source_type"', 1)[1].split("</select>", 1)[0]
        mail_dest = form.text.split('name="mail_dest_type"', 1)[1].split("</select>", 1)[0]
        assert '<option value="ews"' in mail_source
        assert '<option value="ews"' in mail_dest
        assert 'name="mail_source_ews_auth"' in form.text
        assert 'name="mail_dest_ews_auth"' in form.text
        bulk_form = client.get("/jobs/bulk")
        assert bulk_form.status_code == 200
        bulk_mail_source = bulk_form.text.split('name="mail_source_type"', 1)[1].split("</select>", 1)[0]
        bulk_mail_dest = bulk_form.text.split('name="mail_dest_type"', 1)[1].split("</select>", 1)[0]
        assert '<option value="ews"' in bulk_mail_source
        assert '<option value="ews"' in bulk_mail_dest
        account_form = client.get("/accounts/new")
        assert account_form.status_code == 200
        assert '<option value="ews"' in account_form.text
        assert 'name="ews_auth"' in account_form.text
        assert 'value="ews_impersonation"' in account_form.text
        assert 'value="ews_delegate"' in account_form.text
        contacts_dest = form.text.split('name="contacts_dest_type"', 1)[1].split("</select>", 1)[0]
        assert '<option value="graph"' in contacts_dest
        calendars_dest = form.text.split('name="calendars_dest_type"', 1)[1].split("</select>", 1)[0]
        assert '<option value="graph"' in calendars_dest

        invalid = client.post("/jobs", data={"name": ""})
        assert invalid.status_code == 422
        assert "Configure a source and a destination" in invalid.text
        response = client.post(
            "/jobs",
            data={
                "name": "UI migration",
                "mail_source_type": "imap",
                "mail_source_host": "source.example",
                "mail_source_username": "alice",
                "mail_source_password": "html-secret",
                "mail_dest_type": "imap",
                "mail_dest_host": "dest.example",
                "mail_dest_username": "alice",
                "mail_dest_password": "html-secret",
                "workers": "1",
                "dedup_scope": "folder",
                "skip_deleted": "on",
                "verify": "on",
                "sync_flags_labels": "on",
                "update_changed_items": "on",
                "full_check_hours": "36",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        job_id = int(response.headers["location"].split("/")[-1])
        options = store.get_job(job_id)["config"]["options"]
        assert options["sync_flags_labels"] is True
        assert options["update_changed_items"] is True
        assert options["full_check_hours"] == 36
        assert options["remove_stale_labels"] is False
        for url in ("/", f"/jobs/{job_id}", f"/jobs/{job_id}/fragment", "/jobs/fragment"):
            page = client.get(url)
            assert page.status_code == 200
            assert "html-secret" not in page.text
        api = client.get("/api/jobs")
        assert "html-secret" not in api.text
        assert client.get("/healthz").json() == {"ok": True}


def test_completed_dry_run_fragment_includes_status_and_actions(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    config = mail_config()
    config.options.dry_run = True
    job_id = completed_job(manager, store, config)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.get(f"/jobs/{job_id}/fragment")

    assert response.status_code == 200
    assert "badge-completed" in response.text
    assert "Dry run" in response.text
    assert f'href="/jobs/{job_id}/edit">Edit</a>' in response.text
    assert "Run for real" in response.text
    assert '<summary class="button secondary">More</summary>' in response.text
    menu_html = response.text.split('<details class="menu">', 1)[1].split("</details>", 1)[0]
    assert f'action="/jobs/{job_id}/clone"' in menu_html
    assert f'action="/jobs/{job_id}/forget" data-confirm="Forget all migration progress?"' in menu_html
    assert (
        f'action="/jobs/{job_id}/delete" data-confirm="Delete this migration and its uploaded files?"'
        in menu_html
    )
    assert f'<form method="post" action="/jobs/{job_id}/delete"' in menu_html
    assert '<button class="button danger">Delete</button>' in menu_html


def test_localtime_filter_formats_local_and_iso_timestamps():
    timestamp = 1_767_000_000
    local_timestamp = datetime.fromtimestamp(timestamp).astimezone()

    localtime_filter = templates.env.filters["localtime"]
    assert localtime_filter(timestamp) == local_timestamp.strftime("%Y-%m-%d %H:%M:%S")
    assert localtime_filter(timestamp, iso=True) == local_timestamp.isoformat(timespec="seconds")


def test_job_summary_uses_readable_kind_and_endpoint_labels():
    config = {
        "name": "Readable migration",
        "options": Options().to_dict(),
        "endpoints": {
            "mail": {"source": Endpoint("gmail").to_dict(), "dest": Endpoint("jmap").to_dict()},
            "contacts": {
                "source": Endpoint("carddav").to_dict(),
                "dest": Endpoint("carddav").to_dict(),
            },
            "calendars": {
                "source": Endpoint("graph").to_dict(),
                "dest": Endpoint("ews").to_dict(),
            },
            "settings": {
                "source": Endpoint("graph_settings").to_dict(),
                "dest": Endpoint("ews_settings").to_dict(),
            },
        },
    }

    summary = _format_job({"id": 1, "status": "completed", "config": config})["summary"]

    assert summary == (
        "Mail: Gmail → JMAP · Contacts: CardDAV → CardDAV · "
        "Calendars: Microsoft 365 → Exchange (EWS) · "
        "Account settings: Microsoft 365 → Exchange (EWS)"
    )


def test_running_job_fragment_includes_pause_but_not_edit(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = manager.create_job(mail_config())
    manager._scheduler_loop = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        store.update_job(job_id, status="running")
        response = client.get(f"/jobs/{job_id}/fragment")

    assert response.status_code == 200
    assert "badge-running" in response.text
    assert "Pause" in response.text
    assert "Edit" not in response.text


def test_contacts_jmap_destination_inherits_mail_jmap_url_and_token(tmp_path):
    class CapturingManager:
        config = None

        def start(self):
            return None

        def stop(self):
            return None

        def create_job(self, config):
            self.config = config
            return 42

    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    manager = CapturingManager()
    app = create_app(settings, Store(settings.db_path), manager)
    with TestClient(app) as client:
        response = client.post(
            "/jobs",
            data={
                "name": "Contacts migration",
                "mail_source_type": "imap",
                "mail_source_host": "imap.example.test",
                "mail_source_username": "alice",
                "mail_source_password": "source-secret",
                "mail_dest_type": "jmap",
                "mail_dest_url": "https://mail.example.test",
                "mail_dest_username": "alice",
                "mail_dest_token": "mail-token",
                "contacts_source_type": "carddav",
                "contacts_source_url": "https://contacts.example.test",
                "contacts_source_username": "alice",
                "contacts_source_password": "dav-secret",
                "contacts_dest_type": "jmap",
            },
            follow_redirects=False,
        )
    assert response.status_code == 303
    destination = manager.config.endpoints["contacts"]["dest"]
    assert destination.url == "https://mail.example.test"
    assert destination.username == "alice"
    assert destination.token == "mail-token"
    assert destination.password == ""


def test_api_test_manage_sieve_login_lists_scripts(tmp_path, monkeypatch):
    calls = []

    class FakeManageSieveClient:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def connect(self):
            calls.append(("connect", self.endpoint.host))

        def scripts(self):
            calls.append(("scripts",))
            return [{"name": "active", "active": True}]

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("emailsync.web.app.ManageSieveClient", FakeManageSieveClient)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {
                    "type": "managesieve",
                    "host": "sieve.example.test",
                    "username": "alice",
                },
            },
        )

    assert response.json() == {
        "ok": True,
        "detail": "Connection successful; found 1 Sieve script(s).",
        "folders": [],
    }
    assert calls == [("connect", "sieve.example.test"), ("scripts",), ("close",)]


@pytest.mark.parametrize(
    ("available", "ok", "detail"),
    (
        (True, True, "Connection successful."),
        (
            False,
            False,
            "JMAP server does not advertise the Sieve capability required for account settings.",
        ),
    ),
)
def test_api_test_jmap_settings_requires_sieve_capability(tmp_path, monkeypatch, available, ok, detail):
    calls = []

    class FakeJmapClient:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def connect(self, capability):
            calls.append(("connect", capability))

        def has_capability(self, capability):
            calls.append(("has_capability", capability))
            return available

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("emailsync.web.app.JmapClient", FakeJmapClient)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "dest",
                "endpoint": {
                    "type": "jmap",
                    "url": "https://jmap.example.test",
                    "username": "alice",
                },
            },
        )

    data = response.json()
    assert data["ok"] is ok
    assert data["detail"] == detail
    assert calls[0] == ("connect", "urn:ietf:params:jmap:sieve")
    assert calls[1] == ("has_capability", "urn:ietf:params:jmap:sieve")
    assert calls[-1] == ("close",)


def test_api_test_gmail_settings_reports_filter_and_send_as_counts(tmp_path, monkeypatch):
    calls = []

    class FakeGmailSettingsClient:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def connect(self):
            calls.append(("connect", self.endpoint.account_id))

        def filters(self):
            calls.append(("filters",))
            return [{}, {}]

        def send_as(self):
            calls.append(("send_as",))
            return [{}]

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("emailsync.web.app.GmailSettingsClient", FakeGmailSettingsClient)
    monkeypatch.setattr(
        "emailsync.web.app.resolve_endpoint",
        lambda endpoint, *_args, **_kwargs: endpoint,
    )
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {"type": "gmail_api", "account_id": 42},
            },
        )

    assert response.json() == {
        "ok": True,
        "detail": "Connection successful; found 2 Gmail filter(s) and 1 sendAs address(es).",
        "folders": [],
    }
    assert calls == [("connect", 42), ("filters",), ("send_as",), ("close",)]


def test_api_test_gmail_settings_requires_saved_account(tmp_path):
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {"type": "gmail_api"},
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Gmail settings require a saved Google OAuth or Google Workspace service-account account."
    )


def test_api_test_graph_settings_reports_rule_count(tmp_path, monkeypatch):
    calls = []

    class FakeGraphSettingsClient:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def connect(self):
            calls.append(("connect", self.endpoint.account_id))

        def rules(self):
            calls.append(("rules",))
            return [{}, {}]

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("emailsync.web.app.GraphSettingsClient", FakeGraphSettingsClient)
    monkeypatch.setattr(
        "emailsync.web.app.resolve_endpoint",
        lambda endpoint, *_args, **_kwargs: endpoint,
    )
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {"type": "graph_settings", "account_id": 42},
            },
        )

    assert response.json() == {
        "ok": True,
        "detail": "Connection successful; found 2 Microsoft 365 inbox rule(s).",
        "folders": [],
    }
    assert calls == [("connect", 42), ("rules",), ("close",)]


def test_api_test_graph_settings_requires_saved_account(tmp_path):
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {"type": "graph_settings"},
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Microsoft 365 settings require a saved Microsoft account."


def test_api_test_ews_settings_reports_rule_count(tmp_path, monkeypatch):
    calls = []

    class FakeEwsSettingsClient:
        def __init__(self, endpoint):
            self.endpoint = endpoint

        def connect(self):
            calls.append(("connect", self.endpoint.account_id))

        def rules(self):
            calls.append(("rules",))
            return [{}]

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("emailsync.web.app.EwsSettingsClient", FakeEwsSettingsClient)
    monkeypatch.setattr(
        "emailsync.web.app.resolve_endpoint",
        lambda endpoint, *_args, **_kwargs: endpoint,
    )
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {"type": "ews_settings", "account_id": 42},
            },
        )

    assert response.json() == {
        "ok": True,
        "detail": "Connection successful; found 1 Exchange inbox rule(s).",
        "folders": [],
    }
    assert calls == [("connect", 42), ("rules",), ("close",)]


def test_api_test_ews_settings_requires_saved_account(tmp_path):
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "settings",
                "side": "source",
                "endpoint": {"type": "ews_settings"},
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Exchange settings require a saved EWS account."


def test_api_test_lists_jmap_dav_destination_collections(tmp_path, monkeypatch):
    class FakeJmapDestination:
        collections = [{"displayname": "Default", "id": "address-book-1"}]

        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind

        def connect(self):
            return self

        def close(self):
            return None

    monkeypatch.setattr("emailsync.web.app.JmapDavDestination", FakeJmapDestination)
    settings, store, manager = make_manager(tmp_path)
    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "contacts",
                "side": "dest",
                "endpoint": {
                    "type": "jmap",
                    "url": "https://jmap.example",
                    "username": "alice",
                },
            },
        )
    assert response.status_code == 200
    assert response.json()["folders"] == [{"source": "Default", "target": "address-book-1"}]


def test_api_test_connects_jmap_mail_destination_without_listing_folders(tmp_path, monkeypatch):
    connected = []

    class FakeJmapDestination:
        def __init__(self, endpoint, _options):
            connected.append(endpoint)

        def connect(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_dest", FakeJmapDestination)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "mail",
                "side": "dest",
                "endpoint": {
                    "type": "jmap",
                    "url": "https://jmap.example",
                    "username": "alice",
                    "token": "jmap-token",
                },
            },
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "detail": "Connection successful.", "folders": []}
    assert len(connected) == 1
    assert connected[0].type == "jmap"


def test_graph_endpoint_apis_list_source_collections(tmp_path, monkeypatch):
    closed = []

    class FakeGraphSource:
        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind

        def connect(self):
            return self

        def scopes(self):
            return [
                DavScope("Contacts", {"href": "/me/contacts"}),
                DavScope("Work", {"href": "/me/contactFolders/work/contacts"}),
            ]

        def close(self):
            closed.append(self.kind)

    monkeypatch.setattr("emailsync.web.app.GraphSource", FakeGraphSource)
    settings, store, manager = make_manager(tmp_path)
    with TestClient(create_app(settings, store, manager)) as client:
        tested = client.post(
            "/api/test",
            json={
                "kind": "contacts",
                "side": "source",
                "endpoint": {"type": "graph"},
            },
        )
        collections = client.post(
            "/api/collections",
            json={"kind": "contacts", "source": {"type": "graph"}},
        )

    assert tested.status_code == 200
    assert tested.json()["folders"] == [
        {"source": "Contacts", "target": "Contacts"},
        {"source": "Work", "target": "Work"},
    ]
    assert collections.json()["ok"] is True
    assert {row["name"] for row in collections.json()["rows"]} == {"Contacts", "Work"}
    assert closed == ["contacts", "contacts"]


def test_graph_contacts_destination_apis_test_and_load_collections(tmp_path, monkeypatch):
    closed = []

    class FakeGraphSource:
        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind

        def connect(self):
            return self

        def scopes(self):
            return [DavScope("Takeout", {"href": "/file/contacts"})]

        def close(self):
            closed.append("source")

    class FakeGraphDestination:
        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind
            self.collections = [
                {"href": "/me/contacts", "id": None, "displayname": "Contacts"},
                {
                    "href": "/me/contactFolders/work/contacts",
                    "id": "work",
                    "displayname": "Work",
                },
            ]

        def connect(self):
            return self

        def close(self):
            closed.append("destination")

    monkeypatch.setattr("emailsync.web.app.GraphSource", FakeGraphSource)
    monkeypatch.setattr("emailsync.web.app.GraphContactsDestination", FakeGraphDestination)
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    with TestClient(create_app(settings, store, manager)) as client:
        tested = client.post(
            "/api/test",
            json={
                "kind": "contacts",
                "side": "dest",
                "endpoint": {"type": "graph"},
            },
        )
        collections = client.post(
            "/api/collections",
            json={
                "kind": "contacts",
                "source": {"type": "graph"},
                "dest": {"type": "graph"},
            },
        )

    assert tested.status_code == 200
    assert tested.json()["folders"] == [
        {"source": "Contacts", "target": "/me/contacts"},
        {"source": "Work", "target": "/me/contactFolders/work/contacts"},
    ]
    assert collections.json()["ok"] is True
    assert collections.json()["rows"][0]["name"] == "Takeout"
    assert collections.json()["dest_collections"] == ["Contacts", "Work"]
    assert closed == ["destination", "source", "destination"]


def test_ews_contacts_destination_apis_test_and_load_collections(tmp_path, monkeypatch):
    closed = []

    class FakeEwsSource:
        def __init__(self, endpoint, kind, **_kwargs):
            self.endpoint = endpoint
            self.kind = kind

        def connect(self):
            return self

        def scopes(self):
            return [DavScope("Radicale", {"id": "source-collection"})]

        def close(self):
            closed.append("source")

    class FakeEwsDestination:
        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind
            self.collections = [
                {"href": "ews://contacts/default", "displayname": "Contacts"},
                {"href": "ews://contacts/child", "displayname": "Work › Friends"},
            ]

        def connect(self):
            return self

        def close(self):
            closed.append("destination")

    monkeypatch.setattr("emailsync.web.app.EwsDavSource", FakeEwsSource)
    monkeypatch.setattr("emailsync.web.app.EwsContactsDestination", FakeEwsDestination)
    settings, store, manager = make_manager(tmp_path)
    with TestClient(create_app(settings, store, manager)) as client:
        tested = client.post(
            "/api/test",
            json={
                "kind": "contacts",
                "side": "dest",
                "endpoint": {
                    "type": "ews",
                    "url": "https://ews.example.test/EWS/Exchange.asmx",
                    "username": "alice@example.test",
                    "password": "secret",
                    "ews_auth": "basic",
                },
            },
        )
        collections = client.post(
            "/api/collections",
            json={
                "kind": "contacts",
                "source": {
                    "type": "ews",
                    "url": "https://ews.example.test/EWS/Exchange.asmx",
                    "username": "alice@example.test",
                    "password": "secret",
                },
                "dest": {
                    "type": "ews",
                    "url": "https://ews.example.test/EWS/Exchange.asmx",
                    "username": "alice@example.test",
                    "password": "secret",
                },
            },
        )

    assert tested.status_code == 200
    assert tested.json()["folders"] == [
        {"source": "Contacts", "target": "ews://contacts/default"},
        {"source": "Work › Friends", "target": "ews://contacts/child"},
    ]
    assert collections.json()["ok"] is True
    assert collections.json()["dest_collections"] == ["Contacts", "Work › Friends"]
    assert closed == ["destination", "source", "destination"]


def test_ews_source_apis_preserve_manual_basic_auth_for_contacts_and_calendars(tmp_path, monkeypatch):
    captured = []
    closed = []

    class FakeEwsDavSource:
        def __init__(self, endpoint, kind, **_kwargs):
            captured.append((endpoint.ews_auth, kind))

        def connect(self):
            return self

        def scopes(self):
            return [DavScope("EWS collection", {"id": "folder-1", "displayname": "EWS collection"})]

        def close(self):
            closed.append(True)

    monkeypatch.setattr("emailsync.web.app.EwsDavSource", FakeEwsDavSource)
    settings, store, manager = make_manager(tmp_path)
    endpoint = {
        "type": "ews",
        "url": "http://mail.example.test/EWS/Exchange.asmx",
        "username": "alice@example.test",
        "password": "secret",
        "ews_auth": "basic",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        tested = client.post(
            "/api/test",
            json={"kind": "contacts", "side": "source", "endpoint": endpoint},
        )
        collections = client.post(
            "/api/collections",
            json={"kind": "calendars", "source": endpoint},
        )

    assert tested.status_code == 200
    assert tested.json()["folders"] == [{"source": "EWS collection", "target": "EWS collection"}]
    assert collections.json()["ok"] is True
    assert collections.json()["rows"][0]["name"] == "EWS collection"
    assert captured == [("basic", "contacts"), ("basic", "calendars")]
    assert closed == [True, True]


def test_graph_calendars_destination_apis_test_and_load_collections(tmp_path, monkeypatch):
    closed = []

    class FakeGraphSource:
        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind

        def connect(self):
            return self

        def scopes(self):
            return [DavScope("Takeout", {"href": "/file/calendar"})]

        def close(self):
            closed.append("source")

    class FakeGraphDestination:
        def __init__(self, endpoint, kind):
            self.endpoint = endpoint
            self.kind = kind
            self.collections = [
                {
                    "href": "/me/calendars/calendar-1/events",
                    "id": "calendar-1",
                    "displayname": "Work",
                }
            ]

        def connect(self):
            return self

        def close(self):
            closed.append("destination")

    monkeypatch.setattr("emailsync.web.app.GraphSource", FakeGraphSource)
    monkeypatch.setattr("emailsync.web.app.GraphCalendarsDestination", FakeGraphDestination)
    settings, store, manager = make_manager(tmp_path)
    manager._scheduler_loop = lambda: None
    with TestClient(create_app(settings, store, manager)) as client:
        tested = client.post(
            "/api/test",
            json={
                "kind": "calendars",
                "side": "dest",
                "endpoint": {"type": "graph"},
            },
        )
        collections = client.post(
            "/api/collections",
            json={
                "kind": "calendars",
                "source": {"type": "graph"},
                "dest": {"type": "graph"},
            },
        )

    assert tested.status_code == 200
    assert tested.json()["folders"] == [{"source": "Work", "target": "/me/calendars/calendar-1/events"}]
    assert collections.json()["ok"] is True
    assert collections.json()["rows"][0]["name"] == "Takeout"
    assert collections.json()["dest_collections"] == ["Work"]
    assert closed == ["destination", "source", "destination"]


@pytest.mark.parametrize("path", ("/api/test", "/api/collections"))
def test_unsaved_contacts_jmap_destination_inherits_mail_settings(tmp_path, monkeypatch, path):
    captured = []

    class FakeJmapDestination:
        collections = [{"displayname": "Default", "id": "address-book-1"}]

        def __init__(self, endpoint, _kind):
            captured.append(endpoint)

        def connect(self):
            return self

        def close(self):
            return None

    class FakeDavClient:
        def __init__(self, _endpoint, _protocol):
            pass

        def discover(self):
            return "home", [{"href": "source-book", "displayname": "Source"}]

        def close(self):
            return None

    monkeypatch.setattr("emailsync.web.app.JmapDavDestination", FakeJmapDestination)
    if path == "/api/collections":
        monkeypatch.setattr("emailsync.web.app.DavClient", FakeDavClient)
    settings, store, manager = make_manager(tmp_path)
    payload = {
        "kind": "contacts",
        "mail_endpoints": {
            "dest": {
                "type": "jmap",
                "url": "https://mail.example.test",
                "username": "  alice  ",
                "token": "mail-token",
            }
        },
    }
    if path == "/api/test":
        payload.update(
            {
                "side": "dest",
                "endpoint": {"type": "jmap", "url": "", "username": "", "password": ""},
            }
        )
    else:
        payload.update(
            {
                "source": {"type": "carddav", "url": "https://contacts.example.test"},
                "dest": {"type": "jmap", "url": "", "username": "", "password": ""},
            }
        )

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(path, json=payload)

    assert response.status_code == 200
    assert captured[0].url == "https://mail.example.test"
    assert captured[0].username == "alice"
    assert captured[0].password == ""
    assert captured[0].token == "mail-token"


def test_api_folders_returns_rows_and_destination_names(tmp_path, monkeypatch):
    class FakeSource:
        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return self

        def folders(self):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return [Folder("INBOX"), Folder("Work")]

        def close(self):
            pass

    class FakeDestination:
        id_to_path = {"inbox-id": "INBOX", "work-id": "Work/Projects"}

        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return self

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    monkeypatch.setattr("emailsync.web.app.make_dest", FakeDestination)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/folders",
            json={
                "source": {"type": "imap", "host": "source.example", "username": "alice"},
                "dest": {"type": "jmap", "url": "https://dest.example", "username": "alice"},
                "options": {"folder_map": {"Work": "Projects"}},
            },
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert [row["key"] for row in body["rows"]] == ["INBOX", "Work"]
    assert body["rows"][1]["dest"] == "Projects"
    assert body["dest_folders"] == ["INBOX", "Work/Projects"]
    assert body["dest_detail"] == ""


def test_api_folders_applies_proton_bridge_layout_option(tmp_path, monkeypatch):
    class FakeSource:
        def __init__(self, _endpoint, options):
            assert options.proton_bridge_layout is True

        def connect(self):
            return self

        def folders(self):
            return [
                Folder("All Mail"),
                Folder("Starred"),
                Folder("Labels/Travel"),
            ]

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/folders",
            json={
                "source": {"type": "imap", "host": "source.example", "username": "alice"},
                "dest": None,
                "options": {"proton_bridge_layout": True},
            },
        )

    body = response.json()
    assert response.status_code == 200
    assert {row["name"] for row in body["rows"]} == {"Labels/Travel"}
    assert body["rows"][0]["default_target"] == "Travel"


def test_api_folders_omits_unselectable_imap_destination_folders(tmp_path, monkeypatch):
    class FakeSource:
        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            return self

        def folders(self):
            return [Folder("INBOX")]

        def close(self):
            pass

    class FakeDestination:
        folders = {
            folder.name: folder
            for folder in (
                Folder("INBOX"),
                Folder("Work"),
                Folder("Container", flags=("\\NoSelect",)),
            )
        }

        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    monkeypatch.setattr("emailsync.web.app.make_dest", FakeDestination)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/folders",
            json={
                "source": {"type": "imap", "host": "source.example", "username": "alice"},
                "dest": {"type": "imap", "host": "dest.example", "username": "alice"},
            },
        )

    assert response.status_code == 200
    assert response.json()["dest_folders"] == ["INBOX", "Work"]


def test_api_folders_destination_failure_is_non_fatal(tmp_path, monkeypatch):
    class FakeSource:
        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            return self

        def folders(self):
            return [Folder("INBOX")]

        def close(self):
            pass

    class BrokenDestination:
        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            raise RuntimeError("destination is unavailable")

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    monkeypatch.setattr("emailsync.web.app.make_dest", BrokenDestination)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/folders",
            json={
                "source": {"type": "imap", "host": "source.example", "username": "alice"},
                "dest": {"type": "imap", "host": "dest.example", "username": "alice"},
            },
        )

    body = response.json()
    assert body["ok"] is True
    assert [row["name"] for row in body["rows"]] == ["INBOX"]
    assert body["dest_folders"] == []
    assert body["dest_detail"] == "destination is unavailable"


def test_api_folders_uses_saved_password_for_job_endpoint(tmp_path, monkeypatch):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    manager._schedule_once = lambda: None
    tested = []

    class FakeSource:
        def __init__(self, endpoint, _options):
            tested.append(endpoint)

        def connect(self):
            return self

        def folders(self):
            return [Folder("INBOX")]

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/folders",
            json={
                "job_id": job_id,
                "source": {
                    "type": "gmail",
                    "host": "imap.gmail.com",
                    "username": "alice",
                },
                "dest": None,
            },
        )

    assert response.json()["ok"] is True
    assert tested[0].password == "super-secret"
    assert response.json()["gmail"] is True


def test_ews_test_connection_and_folder_picker_preserve_manual_basic_auth(tmp_path, monkeypatch):
    tested = []

    class FakeSource:
        def __init__(self, endpoint, _options):
            assert endpoint.ews_auth == "basic"
            tested.append(endpoint)

        def connect(self):
            return self

        def scopes(self):
            return [SimpleNamespace(name="INBOX", target="INBOX")]

        def folders(self):
            return [Folder("INBOX")]

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    settings, store, manager = make_manager(tmp_path)
    endpoint = {
        "type": "ews",
        "url": "https://mail.example.test/EWS/Exchange.asmx",
        "username": "alice@example.test",
        "password": "password",
        "ews_auth": "basic",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        connection = client.post(
            "/api/test",
            json={"kind": "mail", "side": "source", "endpoint": endpoint},
        )
        folders = client.post("/api/folders", json={"source": endpoint, "dest": None})

    assert connection.json()["ok"] is True
    assert connection.json()["folders"] == [{"source": "INBOX", "target": "INBOX"}]
    assert folders.json()["ok"] is True
    assert folders.json()["rows"][0]["name"] == "INBOX"
    assert len(tested) == 2
    assert [endpoint.ews_auth for endpoint in tested] == ["basic", "basic"]


def test_ews_destination_test_connection_and_folder_picker_support_basic_auth(tmp_path, monkeypatch):
    tested = []

    class FakeSource:
        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            return self

        def folders(self):
            return [Folder("INBOX")]

        def close(self):
            pass

    class FakeDestination:
        def __init__(self, endpoint, _options):
            assert endpoint.ews_auth == "basic"
            tested.append(endpoint)
            self.folders = {"INBOX": Folder("INBOX"), "Work": Folder("Work")}

        def connect(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    monkeypatch.setattr("emailsync.web.app.make_dest", FakeDestination)
    settings, store, manager = make_manager(tmp_path)
    source = {"type": "imap", "host": "imap.example.test", "username": "alice"}
    destination = {
        "type": "ews",
        "url": "https://mail.example.test/EWS/Exchange.asmx",
        "username": "alice@example.test",
        "password": "password",
        "ews_auth": "basic",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        connection = client.post(
            "/api/test",
            json={"kind": "mail", "side": "dest", "endpoint": destination},
        )
        folders = client.post(
            "/api/folders",
            json={"source": source, "dest": destination},
        )

    assert connection.json()["ok"] is True
    assert connection.json()["folders"] == [
        {"source": "INBOX", "target": "inbox"},
        {"source": "Work", "target": "Work"},
    ]
    assert folders.json()["ok"] is True
    assert folders.json()["dest_folders"] == ["INBOX", "Work"]
    assert len(tested) == 2
    assert [endpoint.ews_auth for endpoint in tested] == ["basic", "basic"]


def test_api_folders_source_failure_returns_no_rows(tmp_path, monkeypatch):
    class BrokenSource:
        def __init__(self, _endpoint, _options):
            pass

        def connect(self):
            raise RuntimeError("source is unavailable")

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", BrokenSource)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/folders",
            json={
                "source": {"type": "imap", "host": "source.example", "username": "alice"},
                "dest": None,
            },
        )

    body = response.json()
    assert body["ok"] is False
    assert body["detail"] == "source is unavailable"
    assert body["rows"] == []


def test_api_collections_returns_carddav_rows_and_jmap_names(tmp_path, monkeypatch):
    class FakeDavClient:
        def __init__(self, _endpoint, protocol):
            assert protocol == "carddav"

        def discover(self):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            return "home", [
                {"href": "work", "displayname": "Work"},
                {"href": "archive", "displayname": "Archive"},
            ]

        def close(self):
            pass

    class FakeJmapDestination:
        closed = False

        def __init__(self, _endpoint, kind):
            assert kind == "contacts"
            self.collections = []

        def connect(self):
            self.collections = [
                {"href": "address-book-1", "displayname": "Shared"},
                {"href": "address-book-2", "displayname": "Personal"},
            ]
            return self

        def close(self):
            type(self).closed = True

    monkeypatch.setattr("emailsync.web.app.DavClient", FakeDavClient)
    monkeypatch.setattr("emailsync.web.app.JmapDavDestination", FakeJmapDestination)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/collections",
            json={
                "kind": "contacts",
                "source": {"type": "carddav", "url": "https://source.example"},
                "dest": {"type": "jmap", "url": "https://dest.example"},
                "options": {
                    "exclude_address_books": ["Archive"],
                    "address_book_map": {"Work": " Shared "},
                },
            },
        )

    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert [(row["key"], row["included"], row["dest"]) for row in body["rows"]] == [
        ("Archive", False, ""),
        ("Work", True, " Shared "),
    ]
    assert body["dest_collections"] == ["Shared", "Personal"]
    assert body["dest_detail"] == ""
    assert FakeJmapDestination.closed is True


def test_api_collections_file_source_requires_saved_job_and_uses_saved_files(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    with TestClient(create_app(settings, store, manager)) as client:
        unsaved = client.post(
            "/api/collections",
            json={"kind": "contacts", "source": {"type": "file"}},
        )

    assert unsaved.json()["ok"] is False
    assert unsaved.json()["detail"] == "Choose a file first."

    path = tmp_path / "team-contacts.vcf"
    path.write_text("BEGIN:VCARD\nVERSION:3.0\nUID:person-1\nFN:Person\nEND:VCARD\n")
    config = mail_config()
    config.endpoints["contacts"] = {
        "source": Endpoint("file", files=[str(path)]),
        "dest": Endpoint(
            "carddav", url="https://contacts.example", username="alice", password="super-secret"
        ),
    }
    job_id = completed_job(manager, store, config)

    with TestClient(create_app(settings, store, manager)) as client:
        saved = client.post(
            "/api/collections",
            json={
                "kind": "contacts",
                "job_id": job_id,
                "source": {"type": "file"},
            },
        )

    assert saved.json()["ok"] is True
    assert [row["name"] for row in saved.json()["rows"]] == ["team-contacts"]


def test_api_collections_destination_failure_is_non_fatal(tmp_path, monkeypatch):
    class FakeDavClient:
        def __init__(self, endpoint, _protocol):
            self.endpoint = endpoint

        def discover(self):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            if self.endpoint.url.endswith("destination.example"):
                raise RuntimeError("destination is unavailable")
            return "home", [{"href": "work", "displayname": "Work"}]

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.DavClient", FakeDavClient)
    settings, store, manager = make_manager(tmp_path)

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/collections",
            json={
                "kind": "calendars",
                "source": {"type": "caldav", "url": "https://source.example"},
                "dest": {"type": "caldav", "url": "https://destination.example"},
            },
        )

    body = response.json()
    assert body["ok"] is True
    assert [row["name"] for row in body["rows"]] == ["Work"]
    assert body["dest_collections"] == []
    assert body["dest_detail"] == "destination is unavailable"


def test_collection_options_parse_and_render_on_edit(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    job_id = completed_job(manager, store, mail_config())

    with TestClient(create_app(settings, store, manager), follow_redirects=False) as client:
        response = client.post(
            f"/jobs/{job_id}/edit",
            data=edit_form_data(
                address_book_map="Work => Shared",
                exclude_address_books="Old book",
                calendar_map="Team => Shared calendar",
                exclude_calendars="Old calendar",
            ),
        )

    assert response.status_code == 303
    saved = manager._load_config(store.get_job(job_id), resolve=False).options
    assert saved.address_book_map == {"Work": "Shared"}
    assert saved.exclude_address_books == ["Old book"]
    assert saved.calendar_map == {"Team": "Shared calendar"}
    assert saved.exclude_calendars == ["Old calendar"]
    values = _config_to_values(store.get_job(job_id)["config"])
    assert values["address_book_map"] == "Work => Shared"
    assert values["exclude_address_books"] == "Old book"
    assert values["calendar_map"] == "Team => Shared calendar"
    assert values["exclude_calendars"] == "Old calendar"


def test_new_and_edit_forms_render_folder_picker_and_saved_advanced_settings(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    config = mail_config()
    config.options.exclude_folders = ["Old"]
    config.options.folder_map = {"INBOX": "Primary", "Missing": "Archive"}
    config.options.address_book_map = {"Work": "Shared"}
    config.options.exclude_address_books = ["Old book"]
    config.options.calendar_map = {"Team": "Shared calendar"}
    config.options.exclude_calendars = ["Old calendar"]
    job_id = completed_job(manager, store, config)
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        new_page = client.get("/jobs/new")
        bulk_page = client.get("/jobs/bulk")
        edit_page = client.get(f"/jobs/{job_id}/edit")

    assert new_page.status_code == 200
    assert bulk_page.status_code == 200
    assert 'id="folder-picker"' in new_page.text
    assert 'id="load-folders"' in new_page.text
    assert "Advanced: exclude list and folder mapping" in new_page.text
    assert (
        "Mail with no label, or whose labels are all unticked, goes to the archive target "
        "(clear it to skip that mail). Spam and Trash are copied only when ticked."
    ) in new_page.text
    assert 'name="folder_map"' in new_page.text
    assert 'name="exclude_folders"' in new_page.text
    assert '<details class="folder-advanced">' in new_page.text
    assert 'data-collection-picker="contacts"' in new_page.text
    assert 'data-collection-picker="calendars"' in new_page.text
    for page in (new_page, bulk_page):
        for kind in ("contacts", "calendars"):
            source_options = page.text.split(f'name="{kind}_source_type"', 1)[1].split("</select>", 1)[0]
            destination_options = page.text.split(f'name="{kind}_dest_type"', 1)[1].split("</select>", 1)[0]
            assert '<option value="ews"' in source_options
            assert '<option value="ews"' in destination_options
    assert "Load address books" in new_page.text
    assert "Load calendars" in new_page.text
    assert 'name="address_book_map"' in new_page.text
    assert 'name="exclude_address_books"' in new_page.text
    assert 'name="calendar_map"' in new_page.text
    assert 'name="exclude_calendars"' in new_page.text
    assert (
        "Keeps eligible mail, contacts, and calendars synchronized; large deletion changes pause for review."
    ) in new_page.text
    assert edit_page.status_code == 200
    assert "INBOX =&gt; Primary" in edit_page.text
    assert "Missing =&gt; Archive" in edit_page.text
    assert ">Old</textarea>" in edit_page.text
    assert "Work =&gt; Shared" in edit_page.text
    assert ">Old book</textarea>" in edit_page.text
    assert "Team =&gt; Shared calendar" in edit_page.text
    assert ">Old calendar</textarea>" in edit_page.text


def test_provider_preset_json_and_picker_render_on_job_and_account_forms(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    account_id = store.create_account(
        "IMAP account",
        {"type": "imap", "host": "imap.example.test", "username": "alice"},
        manager.secretbox.encrypt({}),
    )
    saved_account_config = mail_config()
    saved_account_config.endpoints["mail"]["source"].type = "imap"
    saved_account_config.endpoints["mail"]["source"].account_id = account_id
    saved_account_job_id = completed_job(manager, store, saved_account_config)
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        job_page = client.get("/jobs/new")
        saved_account_job_page = client.get(f"/jobs/{saved_account_job_id}/edit")
        new_account_page = client.get("/accounts/new")
        saved_account_page = client.get(f"/accounts/{account_id}")

    for page in (job_page, saved_account_job_page, new_account_page, saved_account_page):
        assert page.status_code == 200
        assert page.text.count('id="provider-presets"') == 1
        encoded_presets = page.text.split('id="provider-presets">', 1)[1].split("</script>", 1)[0]
        presets = json.loads(encoded_presets)
        assert set(presets) == {"imap", "jmap", "carddav", "caldav"}
        assert "data-provider-preset" in page.text
        assert "data-provider-preset-hint" in page.text
        assert "Fill in settings for…" in page.text
        assert "Use Gmail settings" not in page.text
        assert "Use Stalwart JMAP" not in page.text

    assert 'data-target="mail_source"' in job_page.text
    assert 'class="provider-preset-field" data-provider-preset-field hidden' in saved_account_job_page.text
    assert ">Test connection</button>" in saved_account_job_page.text
    assert 'data-target="account"' in new_account_page.text
    assert 'data-target="account"' in saved_account_page.text
    assert "Tenant ID, domain, or OAuth tenant (Microsoft only)" in new_account_page.text
    assert 'placeholder="common, consumers, or a tenant ID/domain"' in new_account_page.text
    job_presets = json.loads(job_page.text.split('id="provider-presets">', 1)[1].split("</script>", 1)[0])
    assert next(preset for preset in job_presets["imap"] if preset["id"] == "gmail")["fields"] == {
        "host": "imap.gmail.com",
        "port": 993,
        "security": "ssl",
        "insecure_tls": False,
    }


def test_proton_bridge_layout_roundtrips_through_edit_and_clone(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    config = mail_config()
    config.options.proton_bridge_layout = True
    job_id = completed_job(manager, store, config)
    imap_config = mail_config()
    imap_config.endpoints["mail"]["source"].type = "imap"
    imap_config.options.proton_bridge_layout = True
    imap_job_id = completed_job(manager, store, imap_config)
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        edit_page = client.get(f"/jobs/{job_id}/edit")
        imap_edit_page = client.get(f"/jobs/{imap_job_id}/edit")
        response = client.post(
            f"/jobs/{job_id}/edit",
            data=edit_form_data(proton_bridge_layout="on"),
            follow_redirects=False,
        )
        imap_response = client.post(
            f"/jobs/{imap_job_id}/edit",
            data=edit_form_data(mail_source_type="imap", proton_bridge_layout="on"),
            follow_redirects=False,
        )

    assert edit_page.status_code == 200
    assert "data-proton-bridge-layout hidden" in edit_page.text
    assert 'name="proton_bridge_layout" checked' in edit_page.text
    assert imap_edit_page.status_code == 200
    assert "data-proton-bridge-layout hidden" not in imap_edit_page.text
    assert response.status_code == 303
    assert imap_response.status_code == 303
    gmail_saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert gmail_saved.options.proton_bridge_layout is False
    imap_saved_job = store.get_job(imap_job_id)
    imap_saved = manager._load_config(imap_saved_job, resolve=False)
    assert imap_saved.options.proton_bridge_layout is True
    assert _config_to_values(imap_saved_job["config"])["proton_bridge_layout"] == "on"

    clone_id = manager.clone(imap_job_id)
    clone = manager._load_config(store.get_job(clone_id), resolve=False)
    assert clone.options.proton_bridge_layout is True


def test_two_way_contacts_only_ignores_stale_proton_layout_checkbox(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, config_with_contacts())
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            f"/jobs/{job_id}/edit",
            data=edit_form_data(
                mail_source_type="none",
                mail_dest_type="none",
                contacts_source_type="carddav",
                contacts_source_url="https://contacts.source",
                contacts_source_username="alice",
                contacts_dest_type="carddav",
                contacts_dest_url="https://contacts.dest",
                contacts_dest_username="alice",
                sync_interval_minutes="15",
                two_way="on",
                proton_bridge_layout="on",
            ),
            follow_redirects=False,
        )

    assert response.status_code == 303
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.options.two_way is True
    assert saved.endpoints["mail"]["source"] is None
    assert saved.options.proton_bridge_layout is False


def test_edit_page_prefills_settings_and_never_renders_secrets(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    config = mail_config()
    config.options.dry_run = True
    config.options.folder_map = {"INBOX": "Work"}
    config.endpoints["mail"]["source"].insecure_tls = True
    job_id = completed_job(manager, store, config)
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        page = client.get(f"/jobs/{job_id}/edit")
        assert page.status_code == 200
        assert 'value="Gmail migration"' in page.text
        assert 'value="imap.gmail.com"' in page.text
        assert "INBOX =&gt; Work" in page.text
        assert 'name="mail_source_insecure_tls" checked' in page.text
        assert 'name="dry_run" checked' in page.text
        assert "Leave blank to keep the saved password" in page.text
        assert "super-secret" not in page.text
        assert client.get("/jobs/999/edit").status_code == 404


def test_edit_page_shows_existing_file_basenames(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    config = JobConfig(
        "File migration",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("file", files=["/uploads/old/people.vcf", "/uploads/old/groups.zip"]),
                "dest": Endpoint("carddav", url="https://contacts.dest", username="alice"),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )
    job_id = completed_job(manager, store, config)
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        page = client.get(f"/jobs/{job_id}/edit")

    assert "Currently: people.vcf, groups.zip — choose files to replace them" in page.text


def test_edit_post_keeps_blank_password_and_save_and_run_queues_job(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        saved = client.post(f"/jobs/{job_id}/edit", data=edit_form_data(), follow_redirects=False)
        assert saved.status_code == 303
        loaded = manager._load_config(store.get_job(job_id), resolve=False)
        assert loaded.endpoints["mail"]["source"].password == "super-secret"
        assert loaded.endpoints["mail"]["dest"].password == "super-secret"

        queued = client.post(
            f"/jobs/{job_id}/edit",
            data=edit_form_data(then_run="1"),
            follow_redirects=False,
        )
        assert queued.status_code == 303
        assert store.get_job(job_id)["status"] == "queued"


def test_edit_preserves_options_not_in_the_form(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    original = mail_config()
    original.options.dav_match_fingerprint = False
    job_id = completed_job(manager, store, original)
    manager._schedule_once = lambda: None
    edited = mail_config()
    edited.options.dav_match_fingerprint = True

    manager.edit_job(job_id, edited)

    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.options.dav_match_fingerprint is False


def test_edit_preserves_separate_dav_credentials_and_updates_inherited_credentials(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    separate = config_with_contacts("mail-old")
    separate.endpoints["contacts"]["dest"].password = "carddav-own"
    separate_id = completed_job(manager, store, separate)
    inherited_id = completed_job(manager, store, config_with_contacts("mail-old"))
    username_id = completed_job(manager, store, config_with_contacts("mail-old"))
    explicit_id = completed_job(manager, store, config_with_contacts("mail-old"))
    changed_url_id = completed_job(manager, store, config_with_contacts("mail-old"))
    manager._schedule_once = lambda: None
    app = create_app(settings, store, manager)

    def form_data(**overrides):
        return edit_form_data(
            contacts_source_type="carddav",
            contacts_source_url="https://contacts.source",
            contacts_source_username="alice",
            contacts_dest_type="carddav",
            contacts_dest_url="https://contacts.dest",
            contacts_dest_username="alice",
            **overrides,
        )

    with TestClient(app) as client:
        separate_response = client.post(
            f"/jobs/{separate_id}/edit",
            data=form_data(mail_dest_password="mail-new"),
            follow_redirects=False,
        )
        inherited_response = client.post(
            f"/jobs/{inherited_id}/edit",
            data=form_data(mail_dest_password="mail-new"),
            follow_redirects=False,
        )
        username_response = client.post(
            f"/jobs/{username_id}/edit",
            data=form_data(mail_dest_username="bob", mail_dest_password="mail-new"),
            follow_redirects=False,
        )
        explicit_response = client.post(
            f"/jobs/{explicit_id}/edit",
            data=form_data(
                mail_dest_password="mail-new",
                contacts_dest_password="typed-dav",
            ),
            follow_redirects=False,
        )

    assert separate_response.status_code == 303
    assert inherited_response.status_code == 303
    assert username_response.status_code == 303
    assert explicit_response.status_code == 303

    separate_saved = manager._load_config(store.get_job(separate_id), resolve=False)
    inherited_saved = manager._load_config(store.get_job(inherited_id), resolve=False)
    username_saved = manager._load_config(store.get_job(username_id), resolve=False)
    explicit_saved = manager._load_config(store.get_job(explicit_id), resolve=False)
    assert separate_saved.endpoints["contacts"]["dest"].password == "carddav-own"
    assert inherited_saved.endpoints["contacts"]["dest"].password == "mail-new"
    assert username_saved.endpoints["contacts"]["dest"].username == "bob"
    assert username_saved.endpoints["contacts"]["dest"].password == "mail-new"
    assert explicit_saved.endpoints["contacts"]["dest"].password == "typed-dav"

    previous = manager._load_config(store.get_job(changed_url_id), resolve=False)
    changed = manager._load_config(store.get_job(changed_url_id), resolve=False)
    changed.endpoints["mail"]["dest"].password = "mail-new"
    changed.endpoints["contacts"]["dest"].url = "https://contacts.changed"
    changed.endpoints["contacts"]["dest"].password = ""
    errors = merge_saved_settings(changed, previous)
    assert any("Contacts dest: enter the password again" in error for error in errors)
    assert changed.endpoints["contacts"]["dest"].password == ""


def test_edit_reset_warning_requires_confirmation_then_clears_records(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    store.ledger_mark(job_id, "mail", "message-1", db.DONE)
    manager._schedule_once = lambda: None
    data = edit_form_data(mail_dest_url="https://new-mail.example", mail_dest_password="new-secret")

    app = create_app(settings, store, manager)
    with TestClient(app) as client:
        warning = client.post(f"/jobs/{job_id}/edit", data=data)
        assert warning.status_code == 200
        assert "Confirm migration edit" in warning.text
        assert "Changing the source or destination clears the copy records for: mail." in warning.text
        assert "new-secret" not in warning.text
        token = next(iter(app.state.pending_edits))
        assert token in warning.text

        confirmed = client.post(
            f"/jobs/{job_id}/edit/confirm",
            data={"token": token},
            follow_redirects=False,
        )
        assert confirmed.status_code == 303
    assert store.ledger_counts(job_id, "mail") == {}
    assert (
        manager._load_config(store.get_job(job_id), resolve=False).endpoints["mail"]["dest"].password
        == "new-secret"
    )


def test_job_page_edit_dry_run_badge_and_run_for_real(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    dry_config = mail_config()
    dry_config.options.dry_run = True
    dry_job = completed_job(manager, store, dry_config)
    running_job = completed_job(manager, store, mail_config("other-secret"))
    regular_job = completed_job(manager, store, mail_config("regular-secret"))
    manager._schedule_once = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        dashboard = client.get("/")
        detail = client.get(f"/jobs/{dry_job}")
        assert "Dry run" in dashboard.text
        assert "Dry run" in detail.text
        assert f'href="/jobs/{dry_job}/edit"' in detail.text
        assert f'action="/jobs/{dry_job}/run-real"' in detail.text

        run_response = client.post(f"/jobs/{dry_job}/run-real", follow_redirects=False)
        assert run_response.status_code == 303
        assert store.get_job(dry_job)["status"] == "queued"
        assert store.get_job(dry_job)["config"]["options"]["dry_run"] is False
        assert client.post(f"/jobs/{regular_job}/run-real").status_code == 400

        store.update_job(running_job, status="running")
        running_page = client.get(f"/jobs/{running_job}")
        assert f'href="/jobs/{running_job}/edit"' not in running_page.text
        assert client.get(f"/jobs/{running_job}/edit", follow_redirects=False).status_code == 303


def test_create_error_preserves_submitted_values_without_secrets(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None

    def fail_create(_config):
        raise ValueError("Expected account validation failure")

    manager.create_job = fail_create
    data = edit_form_data(mail_source_host="submitted.example", mail_source_password="not-rendered")

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post("/jobs", data=data)

    assert response.status_code == 422
    assert 'value="submitted.example"' in response.text
    assert "not-rendered" not in response.text


def test_edit_error_preserves_submitted_values_without_secrets(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    manager._schedule_once = lambda: None

    def fail_edit(_job_id, _config, **_kwargs):
        raise ValueError("Expected edit validation failure")

    manager.edit_job = fail_edit
    data = edit_form_data(mail_source_host="submitted-edit.example", mail_source_password="not-rendered")

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(f"/jobs/{job_id}/edit", data=data)

    assert response.status_code == 422
    assert 'value="submitted-edit.example"' in response.text
    assert "not-rendered" not in response.text


def test_edit_confirmation_preserves_new_credentials_and_uploads(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    old_dir = settings.uploads_dir / "old"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "people.vcf"
    old_file.write_text("old")
    config = config_with_contacts()
    config.endpoints["contacts"]["source"] = Endpoint("file", files=[str(old_file)])
    job_id = completed_job(manager, store, config)
    store.ledger_mark(job_id, "contacts", "contact-1", db.DONE)
    manager._schedule_once = lambda: None
    data = edit_form_data(
        contacts_source_type="file",
        contacts_dest_type="carddav",
        contacts_dest_url="https://new-contacts.example",
        contacts_dest_username="alice",
        contacts_dest_password="new-secret",
        then_run="1",
    )
    app = create_app(settings, store, manager)

    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/edit",
            data=data,
            files={"contacts_source_files": ("replacement.vcf", b"new", "text/vcard")},
        )
        assert response.status_code == 200
        assert "new-secret" not in response.text
        assert "replacement.vcf" not in response.text
        token = next(iter(app.state.pending_edits))
        pending = app.state.pending_edits[token]
        assert pending.config.endpoints["contacts"]["dest"].password == "new-secret"
        new_file = Path(pending.config.endpoints["contacts"]["source"].files[0])
        assert new_file.read_bytes() == b"new"
        assert new_file.parent.exists()

        confirmed = client.post(
            f"/jobs/{job_id}/edit/confirm",
            data={"token": token},
            follow_redirects=False,
        )

    assert confirmed.status_code == 303
    assert store.get_job(job_id)["status"] == "queued"
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["contacts"]["dest"].password == "new-secret"
    assert saved.endpoints["contacts"]["source"].files == [str(new_file)]
    assert new_file.exists()
    assert not old_dir.exists()
    assert set(settings.uploads_dir.iterdir()) == {new_file.parent}


def test_edit_page_discards_pending_uploads_for_go_back(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, config_with_contacts())
    store.ledger_mark(job_id, "contacts", "contact-1", db.DONE)
    manager._schedule_once = lambda: None
    app = create_app(settings, store, manager)
    data = edit_form_data(
        contacts_source_type="file",
        contacts_dest_type="carddav",
        contacts_dest_url="https://new-contacts.example",
        contacts_dest_username="alice",
        contacts_dest_password="new-secret",
    )

    with TestClient(app) as client:
        confirmation = client.post(
            f"/jobs/{job_id}/edit",
            data=data,
            files={"contacts_source_files": ("replacement.vcf", b"new", "text/vcard")},
        )
        assert confirmation.status_code == 200
        assert f'href="/jobs/{job_id}/edit"' in confirmation.text
        token = next(iter(app.state.pending_edits))
        pending = app.state.pending_edits[token]
        new_file = Path(pending.config.endpoints["contacts"]["source"].files[0])
        assert new_file.exists()

        edit_page = client.get(f"/jobs/{job_id}/edit")

    assert edit_page.status_code == 200
    assert app.state.pending_edits == {}
    assert not new_file.parent.exists()
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["contacts"]["dest"].url == "https://contacts.dest"


def test_unknown_or_expired_confirmation_token_does_not_save(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    store.ledger_mark(job_id, "mail", "message-1", db.DONE)
    manager._schedule_once = lambda: None
    app = create_app(settings, store, manager)
    changed = edit_form_data(mail_dest_url="https://new-mail.example", mail_dest_password="new-secret")

    with TestClient(app) as client:
        unknown = client.post(
            f"/jobs/{job_id}/edit/confirm",
            data={"token": "unknown-token"},
            follow_redirects=False,
        )
        assert unknown.status_code == 303
        assert unknown.headers["location"] == f"/jobs/{job_id}/edit"

        pending_page = client.post(f"/jobs/{job_id}/edit", data=changed)
        assert pending_page.status_code == 200
        token = next(iter(app.state.pending_edits))
        app.state.pending_edits[token].created = time.time() - 1801

        expired = client.post(
            f"/jobs/{job_id}/edit/confirm",
            data={"token": token},
            follow_redirects=False,
        )

    assert expired.status_code == 303
    assert expired.headers["location"] == f"/jobs/{job_id}/edit"
    assert app.state.pending_edits == {}
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["mail"]["dest"].url == "https://mail.example.com"
    assert saved.endpoints["mail"]["dest"].password == "super-secret"
    assert store.ledger_counts(job_id, "mail") == {db.DONE: 1}


def test_api_test_fills_saved_password_for_matching_job_endpoint(tmp_path, monkeypatch):
    settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())
    manager._schedule_once = lambda: None
    tested = []

    class FakeSource:
        def __init__(self, endpoint, _options):
            tested.append(endpoint)

        def connect(self):
            return self

        def scopes(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.make_source", FakeSource)
    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "mail",
                "side": "source",
                "job_id": job_id,
                "endpoint": {
                    "type": "gmail",
                    "host": "imap.gmail.com",
                    "username": "alice",
                },
            },
        )

    assert response.status_code == 200
    assert tested[0].password == "super-secret"


@pytest.mark.parametrize(
    ("field", "value"),
    [("security", "none"), ("security", "starttls"), ("port", 143), ("insecure_tls", True)],
)
def test_edit_job_rejects_saved_password_after_transport_downgrade(tmp_path, field, value):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())

    changed = mail_config(password="")
    setattr(changed.endpoints["mail"]["source"], field, value)
    with pytest.raises(ValueError, match="connection security changed"):
        manager.edit_job(job_id, changed)
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["mail"]["source"].security == "ssl"


def test_edit_job_keeps_saved_password_when_default_port_is_made_explicit(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())

    changed = mail_config(password="")
    changed.endpoints["mail"]["source"].port = 993
    assert manager.edit_job(job_id, changed) == []
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["mail"]["source"].password == "super-secret"


def test_edit_job_accepts_new_password_with_transport_change(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    job_id = completed_job(manager, store, mail_config())

    changed = mail_config(password="replacement")
    changed.endpoints["mail"]["source"].security = "starttls"
    assert manager.edit_job(job_id, changed) == []
    saved = manager._load_config(store.get_job(job_id), resolve=False)
    assert saved.endpoints["mail"]["source"].password == "replacement"


def test_edit_job_rejects_saved_password_after_url_path_case_change(tmp_path):
    _settings, store, manager = make_manager(tmp_path)
    config = mail_config()
    config.endpoints["mail"]["dest"].url = "https://mail.example.com/Alice"
    job_id = completed_job(manager, store, config)

    same = mail_config(password="")
    same.endpoints["mail"]["dest"].url = "https://MAIL.example.com/Alice/"
    assert manager.edit_job(job_id, same) == []

    changed = mail_config(password="")
    changed.endpoints["mail"]["dest"].url = "https://mail.example.com/alice"
    with pytest.raises(ValueError, match="enter the password again"):
        manager.edit_job(job_id, changed)


def test_url_key_keeps_path_case_but_tolerates_schemeless_and_malformed_urls():
    from emailsync.jobs.manager import url_key

    assert url_key("https://Mail.Example.com/Alice/") == url_key("https://mail.example.com/Alice")
    assert url_key("HTTPS://mail.example.com") != url_key("mail.example.com")
    assert url_key("https://mail.example.com/Alice") != url_key("https://mail.example.com/alice")
    assert url_key("Mail.Example.com/dav") == url_key("mail.example.com/dav/")
    assert url_key("mail.example.com/Dav") != url_key("mail.example.com/dav")
    assert url_key("mail.example.com/dav#section") != url_key("https://mail.example.com/dav")
    assert url_key("mail.example.com/dav") == url_key("https://mail.example.com/dav")
    assert url_key("") == url_key(None)
    assert url_key("https://[::1") == url_key("https://[::1")


def test_endpoint_apis_reject_file_paths_outside_uploads(tmp_path, monkeypatch):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    outside = tmp_path / "outside.ics"
    outside.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    opened = []
    monkeypatch.setattr("emailsync.web.app.DavSource", lambda *args, **kwargs: opened.append(args) or None)
    rejected = "Files must be uploaded or chosen from the import folder."

    with TestClient(create_app(settings, store, manager)) as client:
        for files in (
            ["/etc/hosts.ics"],
            [str(outside)],
            [str(settings.uploads_dir / ".." / "outside.ics")],
            [str(settings.uploads_dir / "upload" / "notes.txt")],
        ):
            endpoint = {"type": "file", "files": files}
            tested = client.post(
                "/api/test", json={"kind": "calendars", "side": "source", "endpoint": endpoint}
            )
            assert tested.status_code == 400
            assert tested.json()["detail"] == rejected
            collections = client.post("/api/collections", json={"kind": "calendars", "source": endpoint})
            assert collections.json()["ok"] is False
            assert collections.json()["detail"] == rejected

        not_a_list = client.post(
            "/api/test",
            json={"kind": "contacts", "endpoint": {"type": "file", "files": "/etc/hosts.vcf"}},
        )
        assert not_a_list.status_code == 400
        wrong_side = client.post(
            "/api/test",
            json={"kind": "contacts", "side": "dest", "endpoint": {"type": "file", "files": [str(outside)]}},
        )
        assert wrong_side.status_code == 400

    assert opened == []


def test_endpoint_apis_accept_uploaded_file_paths(tmp_path):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    upload = settings.uploads_dir / "upload-id" / "team-contacts.vcf"

    with TestClient(create_app(settings, store, manager)) as client:
        upload.parent.mkdir(parents=True)
        upload.write_text("BEGIN:VCARD\nVERSION:3.0\nUID:person-1\nFN:Person\nEND:VCARD\n")
        tested = client.post(
            "/api/test",
            json={"kind": "contacts", "side": "source", "endpoint": {"type": "file", "files": [str(upload)]}},
        )

    assert tested.json()["ok"] is True
    assert tested.json()["folders"] == [{"source": "team-contacts", "target": "team-contacts"}]


def test_endpoint_apis_ignore_leftover_files_for_server_endpoints(tmp_path, monkeypatch):
    settings, store, manager = make_manager(tmp_path)
    manager._schedule_once = lambda: None
    seen = []

    class FakeDavClient:
        def __init__(self, endpoint, _kind):
            seen.append(endpoint.files)

        def discover(self):
            return "", [{"displayname": "Personal", "href": "/personal/"}]

        def close(self):
            pass

    monkeypatch.setattr("emailsync.web.app.DavClient", FakeDavClient)

    with TestClient(create_app(settings, store, manager)) as client:
        tested = client.post(
            "/api/test",
            json={
                "kind": "contacts",
                "side": "source",
                "endpoint": {"type": "carddav", "url": "https://dav.example", "files": ["/etc/hosts.vcf"]},
            },
        )

    assert tested.json()["ok"] is True
    assert seen == [[]]
