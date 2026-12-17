import asyncio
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
from emailsync.providers import PROVIDER_PRESETS
from emailsync.web.app import (
    _build_config,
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
        ("stalwart", "managesieve", "target@example.test%admin@example.test", ""),
        ("stalwart", "carddav", "target@example.test%admin@example.test", ""),
        ("stalwart", "caldav", "target@example.test%admin@example.test", ""),
        ("master", "imap", "target@example.test*admin@example.test", ""),
        ("master", "managesieve", "target@example.test*admin@example.test", ""),
        ("authzid", "imap", "admin@example.test", "target@example.test"),
        ("authzid", "managesieve", "admin@example.test", "target@example.test"),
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


def test_generic_saved_account_supports_settings_and_endpoint_connection_values_win():
    account = admin_account("")
    account["config"]["port"] = 993
    account["config"]["security"] = "ssl"
    default_managesieve = Endpoint("managesieve", account_id=1, security="")
    managesieve = Endpoint(
        "managesieve",
        account_id=1,
        host="sieve.endpoint.test",
        port=14190,
        security="none",
    )
    saved_url_jmap = Endpoint("jmap", account_id=1)
    jmap = Endpoint("jmap", account_id=1, url="https://jmap.endpoint.test")

    resolved_default_sieve = resolve_endpoint(default_managesieve, {1: account}, kind="settings")
    resolved_sieve = resolve_endpoint(managesieve, {1: account}, kind="settings")
    resolved_saved_url_jmap = resolve_endpoint(saved_url_jmap, {1: account}, kind="settings")
    resolved_jmap = resolve_endpoint(jmap, {1: account}, kind="settings")

    assert resolved_default_sieve.host == "imap.example.test"
    assert resolved_default_sieve.port == 0
    assert resolved_default_sieve.effective_port() == 4190
    assert resolved_default_sieve.security == "starttls"
    assert resolved_sieve.host == "sieve.endpoint.test"
    assert resolved_sieve.port == 14190
    assert resolved_sieve.security == "none"
    assert resolved_sieve.username == "admin@example.test"
    assert resolved_sieve.password == "admin-secret"
    assert resolved_saved_url_jmap.url == "https://mail.example.test"
    assert resolved_jmap.url == "https://jmap.endpoint.test"
    assert resolved_jmap.password == "admin-secret"


@pytest.mark.parametrize(
    ("mode", "access_type"),
    [
        ("ews_impersonation", "impersonation"),
        ("ews_delegate", "delegate"),
    ],
)
def test_ews_settings_account_compatibility_and_resolution(mode, access_type):
    account = {
        "id": 1,
        "name": "EWS admin",
        "config": {
            "type": "ews",
            "auth_method": "password",
            "admin_mode": mode,
            "url": "https://exchange.example.test/EWS/Exchange.asmx",
            "username": "admin@example.test",
            "ews_auth": "basic",
            "insecure_tls": True,
        },
        "secrets": {"password": "admin-secret"},
    }
    endpoint = Endpoint(
        "ews_settings",
        account_id=1,
        url="https://form.example.test/EWS/Exchange.asmx",
        insecure_tls=False,
        act_as="target@example.test",
    )

    resolved = resolve_endpoint(endpoint, {1: account}, kind="settings")

    assert resolved.type == "ews_settings"
    assert resolved.url == "https://exchange.example.test/EWS/Exchange.asmx"
    assert resolved.insecure_tls is True
    assert resolved.ews_auth == "basic"
    assert resolved.ews_access_type == access_type
    assert resolved.act_as == "target@example.test"
    assert resolved.login_username == "admin@example.test"
    assert resolved.password == "admin-secret"
    assert resolved.describe() == "Exchange settings target@example.test"


def test_ews_settings_is_incompatible_with_non_ews_accounts_and_requires_saved_account():
    account = {
        "name": "Generic",
        "config": {"type": "imap", "auth_method": "password"},
    }
    assert check_account_compat(Endpoint("ews_settings"), account) == (
        "Account 'Generic' is not an EWS account."
    )

    config = JobConfig(
        "EWS settings",
        {
            "settings": {
                "source": Endpoint("ews_settings"),
                "dest": Endpoint("managesieve", host="sieve.example.test"),
            }
        },
        Options(),
    )
    assert any("Exchange settings require a saved EWS account" in error for error in config.validate())


@pytest.mark.parametrize(
    "account_type",
    ["ews", "google_workspace", "microsoft_app", "microsoft"],
)
def test_provider_accounts_are_rejected_for_settings_endpoints(account_type):
    account = {
        "name": "Provider account",
        "config": {
            "type": account_type,
            "auth_method": "password",
            "admin_mode": "",
            "host": "mail.example.test",
            "url": "https://mail.example.test",
        },
    }

    error = check_account_compat(
        Endpoint("managesieve", account_id=1, host="sieve.example.test"),
        account,
        kind="settings",
    )

    assert error and "not compatible with ManageSieve or JMAP account settings" in error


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


def test_save_account_accepts_ews_admin_mode_with_stale_auth_method(tmp_path):
    store, client = account_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Exchange admin",
                "type": "ews",
                "url": "https://exchange.example.test/EWS/Exchange.asmx",
                "username": "admin@example.test",
                "password": "admin-secret",
                "auth_method": "oauth",
                "admin_mode": "ews_impersonation",
                "ews_auth": "basic",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    account_id = int(response.headers["location"].rsplit("/", 1)[-1])
    config = store.get_account(account_id)["config"]
    assert config["auth_method"] == "password"
    assert config["admin_mode"] == "ews_impersonation"


def test_save_account_rejects_token_auth_for_jmap_master_mode(tmp_path):
    _store, client = account_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Invalid JMAP admin",
                "type": "jmap",
                "url": "https://mail.example.test",
                "username": "admin@example.test",
                "token": "static-token",
                "auth_method": "token",
                "admin_mode": "master",
            },
        )

    assert response.status_code == 422
    assert "Admin access needs a password account" in response.text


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
    same_account_sieve = Endpoint("managesieve", account_id=8)
    graph_account = Endpoint("graph", account_id=8)
    delegated_graph_account = Endpoint("graph", account_id=8)
    different_account = Endpoint("carddav", account_id=9)
    admin_accounts = {8: {"config": {"admin_mode": "stalwart"}}}
    delegated_accounts = {8: {"config": {"type": "microsoft", "auth_method": "oauth", "admin_mode": ""}}}

    assert _inherit_mail_settings(same_account, mail, accounts=admin_accounts).act_as == (
        "source@example.test"
    )
    assert _inherit_mail_settings(same_account_sieve, mail, accounts=admin_accounts).act_as == (
        "source@example.test"
    )
    assert _inherit_mail_settings(graph_account, mail, accounts=admin_accounts).act_as == (
        "source@example.test"
    )
    assert _inherit_mail_settings(delegated_graph_account, mail, accounts=delegated_accounts).act_as == ""
    assert _inherit_mail_settings(different_account, mail, accounts=admin_accounts).act_as == ""


@pytest.mark.parametrize(
    ("account_config", "expected"),
    [
        ({"type": "microsoft", "auth_method": "oauth", "admin_mode": ""}, ""),
        ({"type": "imap", "auth_method": "password", "admin_mode": "stalwart"}, "shared@example.test"),
        (
            {"type": "microsoft_app", "auth_method": "client_credentials", "admin_mode": "microsoft"},
            "shared@example.test",
        ),
    ],
)
def test_form_build_inherits_act_as_only_for_admin_accounts(tmp_path, account_config, expected):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    form = FormData(
        {
            "mail_source_type": "imap",
            "mail_source_account_id": "8",
            "mail_source_act_as": "shared@example.test",
            "contacts_source_type": "graph",
            "contacts_source_account_id": "8",
            "contacts_source_act_as": "",
        }
    )

    class Request:
        async def form(self):
            return form

    config, _values, _upload_dirs = asyncio.run(
        _build_config(
            Request(),
            settings,
            accounts={8: {"config": account_config}},
        )
    )

    assert config.endpoints["contacts"]["source"].act_as == expected


@pytest.mark.parametrize(
    ("path", "admin_mode", "account_type", "auth_method", "expected_act_as"),
    [
        ("/api/test", "", "microsoft", "oauth", ""),
        ("/api/collections", "", "microsoft", "oauth", ""),
        ("/api/test", "microsoft", "microsoft_app", "client_credentials", "shared@example.test"),
        (
            "/api/collections",
            "microsoft",
            "microsoft_app",
            "client_credentials",
            "shared@example.test",
        ),
    ],
)
def test_api_graph_target_inherits_act_as_only_for_admin_accounts(
    tmp_path, monkeypatch, path, admin_mode, account_type, auth_method, expected_act_as
):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    if account_type == "microsoft":
        preset = PROVIDER_PRESETS["microsoft"]
        config = {
            "type": account_type,
            "auth_method": auth_method,
            "admin_mode": admin_mode,
            "issuer_url": preset["issuer_url"].format(tenant="common"),
            "client_id": "microsoft-client",
            "scopes": preset["scopes"],
        }
    else:
        config = {
            "type": account_type,
            "auth_method": auth_method,
            "admin_mode": admin_mode,
            "tenant": "contoso.example",
            "app_client_id": "microsoft-app",
        }
    account_id = store.create_account("Microsoft", config, None)
    captured = []

    class FakeGraphSource:
        def __init__(self, endpoint, _kind):
            captured.append(endpoint)

        def connect(self):
            return self

        def scopes(self):
            return []

        def close(self):
            return None

    monkeypatch.setattr("emailsync.web.app.GraphSource", FakeGraphSource)
    with TestClient(create_app(settings, store)) as client:
        payload = {
            "kind": "contacts",
            "mail_endpoints": {
                "source": {
                    "type": "imap",
                    "account_id": account_id,
                    "act_as": "shared@example.test",
                }
            },
        }
        if path == "/api/test":
            payload.update(
                {
                    "side": "source",
                    "endpoint": {"type": "graph", "account_id": account_id},
                }
            )
        else:
            payload["source"] = {"type": "graph", "account_id": account_id}
        response = client.post(path, json=payload)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert captured[0].act_as == expected_act_as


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
        "act_as: actAs" in (Path(__file__).parents[2] / "emailsync" / "web" / "static" / "app.js").read_text()
    )
    assert response.status_code == 200
    assert response.json()["ok"]
    assert resolved_endpoints[0].username == "target@example.test"
    assert resolved_endpoints[0].login_username == "target@example.test%admin@example.test"
