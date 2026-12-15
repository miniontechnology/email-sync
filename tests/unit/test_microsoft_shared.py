from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient

from emailsync.accounts import check_account_compat, resolve_endpoint, supports_act_as
from emailsync.config import Settings
from emailsync.connectors.graph import GRAPH_BASE
from emailsync.crypto import SecretBox
from emailsync.dav.graph_source import GraphSource
from emailsync.db import Store
from emailsync.errors import PermanentError, ReauthRequired
from emailsync.jobs.manager import JobManager
from emailsync.oauth import TokenManager
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.providers import PROVIDER_PRESETS
from emailsync.web.app import create_app


class TokenProvider:
    def token(self, **_kwargs):
        return "graph-token"


def _microsoft_config():
    preset = PROVIDER_PRESETS["microsoft"]
    return {
        "type": "microsoft",
        "url": "",
        "host": "",
        "port": 0,
        "security": "ssl",
        "username": "signed-in@example.test",
        "auth_method": "oauth",
        "admin_mode": "",
        "issuer_url": "https://login.microsoftonline.com/common/v2.0",
        "client_id": "microsoft-client",
        "tenant": "common",
        "scopes": preset["scopes"],
    }


def _account(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    account = store.get_account(account_id)
    return account_id, account


def test_microsoft_shared_scopes_preserve_default_resource_order():
    preset = PROVIDER_PRESETS["microsoft"]

    assert preset["scopes"] == (
        "openid email profile offline_access https://outlook.office.com/IMAP.AccessAsUser.All "
        "https://graph.microsoft.com/Contacts.Read https://graph.microsoft.com/Calendars.Read "
        "https://graph.microsoft.com/Contacts.Read.Shared "
        "https://graph.microsoft.com/Calendars.Read.Shared "
        "https://graph.microsoft.com/Contacts.ReadWrite "
        "https://graph.microsoft.com/Calendars.ReadWrite "
        "https://graph.microsoft.com/Contacts.ReadWrite.Shared "
        "https://graph.microsoft.com/Calendars.ReadWrite.Shared "
        "https://graph.microsoft.com/MailboxSettings.ReadWrite "
        "https://graph.microsoft.com/Mail.ReadWrite"
    )
    assert list(preset["token_scopes"]) == [
        "imap",
        "graph",
        "graph_shared",
        "graph_write",
        "graph_shared_write",
        "graph_settings",
    ]
    assert preset["token_scopes"]["graph"] == (
        "https://graph.microsoft.com/Contacts.Read https://graph.microsoft.com/Calendars.Read offline_access"
    )
    assert preset["token_scopes"]["graph_shared"] == (
        "https://graph.microsoft.com/Contacts.Read.Shared "
        "https://graph.microsoft.com/Calendars.Read.Shared offline_access"
    )
    assert preset["token_scopes"]["graph_write"] == (
        "https://graph.microsoft.com/Contacts.ReadWrite "
        "https://graph.microsoft.com/Calendars.ReadWrite offline_access"
    )
    assert preset["token_scopes"]["graph_shared_write"] == (
        "https://graph.microsoft.com/Contacts.ReadWrite.Shared "
        "https://graph.microsoft.com/Calendars.ReadWrite.Shared offline_access"
    )


def test_supports_act_as_for_delegated_microsoft_and_admin_accounts():
    assert supports_act_as(_microsoft_config())
    assert supports_act_as(_microsoft_config(), "imap")
    assert supports_act_as(_microsoft_config(), "graph")
    assert not supports_act_as(_microsoft_config(), "carddav")
    assert not supports_act_as({"type": "imap", "auth_method": "password"})
    assert supports_act_as({"admin_mode": "stalwart"}, "carddav")


def test_delegated_microsoft_act_as_is_valid_only_for_imap_and_graph():
    account = {"name": "Microsoft", "config": _microsoft_config()}

    for endpoint_type in ("imap", "graph"):
        assert (
            check_account_compat(
                Endpoint(endpoint_type, act_as="shared@example.test"),
                account,
            )
            is None
        )

    for endpoint_type in ("imap", "graph"):
        for act_as in ("shared mailbox@example.test", "shared%mailbox@example.test"):
            error = check_account_compat(Endpoint(endpoint_type, act_as=act_as), account)
            assert error and "Act as mailbox must be at most 254 characters" in error

    generic = {
        "name": "Generic IMAP",
        "config": {
            "type": "imap",
            "auth_method": "password",
            "host": "imap.example.test",
            "username": "admin@example.test",
        },
    }
    assert check_account_compat(Endpoint("imap", act_as="shared@example.test"), generic) == (
        "Act as mailbox needs a saved account with admin access."
    )


def test_resolve_delegated_microsoft_act_as_uses_imap_and_graph_shared_resources(tmp_path):
    account_id, account = _account(tmp_path)

    class TokenManagerStub:
        def __init__(self):
            self.resources = []

        def provider(self, _account_id, resource=None):
            self.resources.append(resource)
            return object()

    token_manager = TokenManagerStub()
    accounts = {account_id: account}

    imap = resolve_endpoint(
        Endpoint("imap", account_id=account_id, act_as="shared@example.test"),
        accounts,
        token_manager,
    )
    graph = resolve_endpoint(
        Endpoint("graph", account_id=account_id, act_as="shared@example.test"),
        accounts,
        token_manager,
    )
    resolve_endpoint(
        Endpoint("graph", account_id=account_id),
        accounts,
        token_manager,
        write=True,
    )
    resolve_endpoint(
        Endpoint("graph", account_id=account_id, act_as="shared@example.test"),
        accounts,
        token_manager,
        write=True,
    )
    resolve_endpoint(Endpoint("graph", account_id=account_id), accounts, token_manager)

    assert imap.username == "shared@example.test"
    assert imap.login_username == imap.authzid == ""
    assert graph.login_username == graph.authzid == ""
    assert [resource for resource in token_manager.resources] == [
        "imap",
        "graph_shared",
        "graph_write",
        "graph_shared_write",
        "graph",
    ]
    assert not imap.microsoft_app_only
    assert "microsoft_app_only" not in imap.to_dict()


def test_job_manager_uses_graph_write_resource_only_for_destination(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    manager = JobManager(store, secretbox, settings)
    config = JobConfig(
        "Graph contacts",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("graph", account_id=account_id),
                "dest": Endpoint("graph", account_id=account_id),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )

    job_id = manager.create_job(config)
    resolved = manager._load_config(store.get_job(job_id))

    assert resolved.endpoints["contacts"]["source"].token_provider.resource == "graph"
    assert resolved.endpoints["contacts"]["dest"].token_provider.resource == "graph_write"


def test_api_graph_destination_uses_shared_write_resource(tmp_path, monkeypatch):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    resources = []

    class FakeGraphDestination:
        def __init__(self, endpoint, kind):
            resources.append(endpoint.token_provider.resource)
            self.collections = []

        def connect(self):
            return self

        def close(self):
            return None

    monkeypatch.setattr("emailsync.web.app.GraphContactsDestination", FakeGraphDestination)
    manager = JobManager(store, secretbox, settings)
    manager._scheduler_loop = lambda: None
    with TestClient(create_app(settings, store, manager)) as client:
        response = client.post(
            "/api/test",
            json={
                "kind": "contacts",
                "side": "dest",
                "endpoint": {
                    "type": "graph",
                    "account_id": account_id,
                    "act_as": "shared@example.test",
                },
            },
        )

    assert response.status_code == 200
    assert resources == ["graph_shared_write"]


@pytest.mark.parametrize("resource", ("graph_shared", "graph_write", "graph_shared_write"))
def test_graph_resource_refresh_uses_scope_and_reauths_on_missing_consent(tmp_path, resource):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    account_id = store.create_account(
        "Microsoft",
        _microsoft_config(),
        secretbox.encrypt(
            {
                "access_token": "imap-token",
                "refresh_token": "refresh-token",
                "expires_at": 9_999_999_999,
            }
        ),
    )
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
                    "authorization_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                    "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                    "scopes_supported": ["offline_access"],
                    "token_endpoint_auth_methods_supported": ["client_secret_post"],
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        form = dict(parse_qsl(request.content.decode()))
        assert form["scope"] == PROVIDER_PRESETS["microsoft"]["token_scopes"][resource]
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "AADSTS65001: consent_required",
            },
        )

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    with pytest.raises(ReauthRequired):
        manager.provider(account_id, resource=resource).token()

    request = next(request for request in requests if request.url.path.endswith("/token"))
    form = dict(parse_qsl(request.content.decode()))
    assert form["scope"] == PROVIDER_PRESETS["microsoft"]["token_scopes"][resource]


@pytest.mark.parametrize("kind", ["contacts", "calendars"])
def test_delegated_graph_shared_mailbox_uses_users_paths(kind):
    requests = []
    endpoint = Endpoint("graph", url=GRAPH_BASE, act_as="shared@example.test")
    endpoint.token_provider = TokenProvider()

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/contactFolders"):
            return httpx.Response(200, json={"value": []}, request=request)
        if request.url.path.endswith("/calendars"):
            return httpx.Response(
                200,
                json={"value": [{"id": "calendar-1", "name": "Calendar"}]},
                request=request,
            )
        return httpx.Response(200, json={"value": []}, request=request)

    source = GraphSource(endpoint, kind, transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        list(source.items(scopes[0]))
        paths = [request.url.path for request in requests]
        assert paths
        assert all(path.startswith("/v1.0/users/shared@example.test/") for path in paths)
        assert any(path.endswith("/contactFolders") for path in paths) == (kind == "contacts")
        assert any(path.endswith("/calendars") for path in paths) == (kind == "calendars")
        assert any(path.endswith("/contacts") for path in paths) == (kind == "contacts")
        assert any(path.endswith("/events") for path in paths) == (kind == "calendars")
    finally:
        source.close()


@pytest.mark.parametrize(
    ("microsoft_app_only", "expected"),
    [
        (
            False,
            "Microsoft Graph refused access to 'shared@example.test'. Your account needs Full Access "
            "to that mailbox (or the folders must be shared with you); if you added the mailbox "
            "after signing in, sign in again to grant shared access.",
        ),
        (True, "Microsoft Graph refused access (HTTP 403): Access denied"),
    ],
)
def test_graph_shared_mailbox_403_guidance_is_delegated_only(microsoft_app_only, expected):
    endpoint = Endpoint("graph", url=GRAPH_BASE, act_as="shared@example.test")
    endpoint.token_provider = TokenProvider()
    endpoint.microsoft_app_only = microsoft_app_only

    def handler(request):
        return httpx.Response(
            403,
            json={"error": {"message": "Access denied"}},
            request=request,
        )

    source = GraphSource(endpoint, "contacts", transport=httpx.MockTransport(handler))
    with pytest.raises(PermanentError) as exc_info:
        source.connect()

    assert str(exc_info.value) == expected


def test_job_form_marks_delegated_microsoft_accounts_as_supporting_act_as(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    manager = JobManager(store, SecretBox.from_settings(settings.secret_key, settings.data_dir), settings)
    manager._scheduler_loop = lambda: None

    with TestClient(create_app(settings, store, manager)) as client:
        response = client.get("/jobs/new")

    assert response.status_code == 200
    assert (
        f'value="{account_id}" data-account-type="microsoft" data-admin-mode="" data-act-as="1"'
        in response.text
    )


def test_bulk_preview_accepts_delegated_microsoft_and_assigns_each_mailbox(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    microsoft_id = store.create_account("Microsoft", _microsoft_config(), None)
    stalwart_id = store.create_account(
        "Stalwart admin",
        {
            "type": "imap",
            "host": "destination.example.test",
            "port": 993,
            "security": "ssl",
            "username": "admin@example.test",
            "auth_method": "password",
            "admin_mode": "stalwart",
        },
        secretbox.encrypt({"password": "admin-password"}),
    )
    manager = JobManager(store, secretbox, settings)
    manager._scheduler_loop = lambda: None
    form = {
        "name": "Delegated migration",
        "users": "source@example.test -> destination@example.test",
        "mail_source_type": "imap",
        "mail_source_account_id": str(microsoft_id),
        "mail_dest_type": "imap",
        "mail_dest_account_id": str(stalwart_id),
        "workers": "1",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        assert preview.status_code == 200
        assert "Delegated migration: source@example.test → destination@example.test" in preview.text
        assert store.list_jobs() == []
        response = client.post(
            "/jobs/bulk",
            data={**form, "confirm": "1"},
            follow_redirects=False,
        )

    assert response.status_code == 303
    job = store.list_jobs()[0]
    endpoints = job["config"]["endpoints"]["mail"]
    assert endpoints["source"]["act_as"] == "source@example.test"
    assert endpoints["dest"]["act_as"] == "destination@example.test"
