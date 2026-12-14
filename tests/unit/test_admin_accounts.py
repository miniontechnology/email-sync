from importlib import import_module
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import FormData

from emailsync.accounts import check_account_compat, resolve_endpoint
from emailsync.config import Settings
from emailsync.db import Store
from emailsync.errors import PermanentError
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import (
    _config_to_values,
    _endpoint_from_form,
    _inherit_mail_settings,
    create_app,
)


def admin_account(mode, separator="*"):
    return {
        "id": 1,
        "name": "Mailbox admin",
        "config": {
            "type": "imap",
            "url": "https://mail.example.test",
            "host": "imap.example.test",
            "username": "admin@example.test",
            "auth_method": "password",
            "admin_mode": mode,
            "master_separator": separator,
        },
        "secrets": {"password": "admin-secret"},
    }


@pytest.mark.parametrize(
    ("mode", "endpoint_type", "login_username", "authzid"),
    [
        ("stalwart", "imap", "target@example.test%admin@example.test", ""),
        ("stalwart", "jmap", "target@example.test%admin@example.test", ""),
        ("stalwart", "carddav", "target@example.test%admin@example.test", ""),
        ("stalwart", "caldav", "target@example.test%admin@example.test", ""),
        ("master", "imap", "target@example.test*admin@example.test", ""),
        ("authzid", "imap", "admin@example.test", "target@example.test"),
    ],
)
def test_resolve_endpoint_constructs_admin_login(mode, endpoint_type, login_username, authzid):
    endpoint = Endpoint(endpoint_type, account_id=1, act_as=" target@example.test ")

    resolved = resolve_endpoint(endpoint, {1: admin_account(mode)})

    assert resolved.username == "target@example.test"
    assert resolved.login_username == login_username
    assert resolved.authzid == authzid
    assert resolved.password == "admin-secret"
    assert "target@example.test" in resolved.describe()
    assert "login_username" not in resolved.to_dict()
    assert "authzid" not in resolved.to_dict()


@pytest.mark.parametrize(
    ("mode", "endpoint_type"),
    [("master", "jmap"), ("authzid", "caldav"), ("stalwart", "gmail")],
)
def test_admin_modes_reject_unsupported_endpoint_types(mode, endpoint_type):
    endpoint = Endpoint(endpoint_type, account_id=1, act_as="target@example.test")

    error = check_account_compat(endpoint, admin_account(mode))

    assert error and "can't be used" in error


def test_admin_endpoint_requires_act_as():
    endpoint = Endpoint("imap", account_id=1)

    with pytest.raises(PermanentError, match="has admin access; enter the mailbox to act as"):
        resolve_endpoint(endpoint, {1: admin_account("stalwart")})


@pytest.mark.parametrize(
    ("mode", "separator", "act_as"),
    [
        ("stalwart", "*", "target%other"),
        ("stalwart", "*", "two words"),
        ("stalwart", "*", "a" * 255),
        ("stalwart", "*", "bad\x7faddress"),
        ("master", "*", "target*other"),
    ],
)
def test_admin_endpoint_rejects_invalid_act_as(mode, separator, act_as):
    endpoint = Endpoint("imap", account_id=1, act_as=act_as)

    with pytest.raises(PermanentError):
        resolve_endpoint(endpoint, {1: admin_account(mode, separator)})


def test_non_admin_and_manual_endpoints_cannot_set_act_as():
    endpoint = Endpoint("imap", account_id=1, act_as="target@example.test")
    non_admin = admin_account("")

    with pytest.raises(PermanentError, match="needs a saved account with admin access"):
        resolve_endpoint(endpoint, {1: non_admin})

    manual = Endpoint("imap", host="imap.example.test", username="admin", act_as="target")
    config = JobConfig(
        "Manual",
        {
            "mail": {
                "source": manual,
                "dest": Endpoint("imap", host="dest.example.test", username="target"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    assert any(
        "Act as mailbox needs a saved account with admin access" in error for error in config.validate()
    )


def test_manual_and_non_admin_endpoints_clear_runtime_login_fields():
    manual = Endpoint("imap", host="imap.example.test")
    manual.login_username = "stale-login"
    manual.authzid = "stale-authzid"
    resolve_endpoint(manual, {})
    assert manual.login_username == ""
    assert manual.authzid == ""

    endpoint = Endpoint("imap", account_id=1)
    endpoint.login_username = "stale-login"
    endpoint.authzid = "stale-authzid"
    resolved = resolve_endpoint(endpoint, {1: admin_account("")})
    assert resolved.login_username == ""
    assert resolved.authzid == ""
    assert resolved.username == "admin@example.test"


def account_client(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    return store, TestClient(create_app(settings, store))


def test_save_account_accepts_master_mode_and_defaults_separator(tmp_path):
    store, client = account_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Stalwart admin",
                "type": "imap",
                "host": "imap.example.test",
                "username": "admin@example.test",
                "password": "admin-secret",
                "auth_method": "password",
                "admin_mode": "master",
                "master_separator": "  ",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    account_id = int(response.headers["location"].rsplit("/", 1)[-1])
    config = store.get_account(account_id)["config"]
    assert config["admin_mode"] == "master"
    assert config["master_separator"] == "*"


@pytest.mark.parametrize(
    ("account_type", "auth_method", "admin_mode", "separator", "message"),
    [
        ("imap", "password", "unsupported", "*", "Unsupported admin access mode"),
        ("google", "oauth", "stalwart", "*", "Admin access needs a password account"),
        ("microsoft", "oauth", "authzid", "*", "Admin access needs a password account"),
        ("jmap", "oauth", "master", "*", "Admin access needs a password account"),
        ("imap", "password", "master", "abcd", "Master user separator"),
        ("imap", "password", "master", "a b", "Master user separator"),
        ("imap", "password", "master", "%", "Master user separator"),
        ("imap", "password", "master", "\x01", "Master user separator"),
    ],
)
def test_save_account_rejects_invalid_admin_configuration(
    tmp_path, account_type, auth_method, admin_mode, separator, message
):
    _store, client = account_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Invalid admin",
                "type": account_type,
                "host": "imap.example.test",
                "url": "https://mail.example.test",
                "username": "admin@example.test",
                "auth_method": auth_method,
                "admin_mode": admin_mode,
                "master_separator": separator,
            },
        )

    assert response.status_code == 422
    assert message in response.text


def test_account_form_explains_admin_access_modes(tmp_path):
    _store, client = account_client(tmp_path)
    with client:
        response = client.get("/accounts/new")

    assert response.status_code == 200
    assert "Stalwart impersonation (user%admin)" in response.text
    assert "Master user (user*admin, Dovecot)" in response.text
    assert "SASL authorization identity (Dovecot, Cyrus)" in response.text
    assert "Stalwart admins need the" in response.text
    assert "impersonate" in response.text


def test_edit_values_restore_act_as_and_mail_settings_inherit_it():
    values = _config_to_values(
        {
            "endpoints": {
                "mail": {"source": {"type": "imap", "act_as": "source@example.test"}},
                "contacts": {"source": {"type": "carddav", "act_as": "target@example.test"}},
            }
        }
    )
    assert values["mail_source_act_as"] == "source@example.test"
    assert values["contacts_source_act_as"] == "target@example.test"

    mail = Endpoint("imap", account_id=8, act_as="source@example.test")
    same_account = Endpoint("carddav", account_id=8)
    graph_account = Endpoint("graph", account_id=8)
    different_account = Endpoint("carddav", account_id=9)

    assert _inherit_mail_settings(same_account, mail).act_as == "source@example.test"
    assert _inherit_mail_settings(graph_account, mail).act_as == "source@example.test"
    assert _inherit_mail_settings(different_account, mail).act_as == ""


def test_endpoint_form_reads_act_as(tmp_path):
    endpoint = _endpoint_from_form(
        FormData(
            {
                "mail_source_type": "imap",
                "mail_source_host": "imap.example.test",
                "mail_source_username": "admin@example.test",
                "mail_source_act_as": "target@example.test",
            }
        ),
        "mail",
        "source",
        tmp_path,
    )

    assert endpoint.act_as == "target@example.test"


def test_job_form_and_test_connection_support_saved_admin_accounts(tmp_path, monkeypatch):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    account_id = store.create_account(
        "Mailbox admin",
        {
            "type": "imap",
            "host": "imap.example.test",
            "username": "admin@example.test",
            "auth_method": "password",
            "admin_mode": "stalwart",
        },
    )

    web_app = import_module("emailsync.web.app")

    resolved_endpoints = []

    class Source:
        def connect(self):
            return self

        def scopes(self):
            return []

        def close(self):
            return None

    def make_source(endpoint, _options):
        resolved_endpoints.append(endpoint)
        return Source()

    monkeypatch.setattr(web_app, "make_source", make_source)
    with TestClient(create_app(settings, store)) as client:
        form = client.get("/jobs/new")
        response = client.post(
            "/api/test",
            json={
                "kind": "mail",
                "side": "source",
                "endpoint": {
                    "type": "imap",
                    "account_id": account_id,
                    "act_as": "target@example.test",
                },
            },
        )

    assert 'data-admin-mode="stalwart"' in form.text
    assert 'name="mail_source_act_as"' in form.text
    assert (
        "act_as: value(`${prefix}_act_as`)"
        in (Path(__file__).parents[2] / "emailsync" / "web" / "static" / "app.js").read_text()
    )
    assert response.status_code == 200
    assert response.json()["ok"]
    assert resolved_endpoints[0].username == "target@example.test"
    assert resolved_endpoints[0].login_username == "target@example.test%admin@example.test"
