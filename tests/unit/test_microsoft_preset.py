import base64
import json
import re
import time
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from emailsync.accounts import check_account_compat, resolve_endpoint
from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.errors import PermanentError
from emailsync.oauth import OAuthService, TokenManager
from emailsync.options import Endpoint
from emailsync.providers import PROVIDER_PRESETS
from emailsync.web.app import create_app

MICROSOFT_CLIENT_REQUIRED = (
    "Microsoft sign-in needs the client ID of your Microsoft Entra app registration; see the README."
)
MICROSOFT_SCOPES = (
    "openid email profile offline_access https://outlook.office.com/IMAP.AccessAsUser.All "
    "https://graph.microsoft.com/Contacts.Read https://graph.microsoft.com/Calendars.Read "
    "https://graph.microsoft.com/Contacts.Read.Shared https://graph.microsoft.com/Calendars.Read.Shared "
    "https://graph.microsoft.com/Contacts.ReadWrite https://graph.microsoft.com/Calendars.ReadWrite "
    "https://graph.microsoft.com/Contacts.ReadWrite.Shared "
    "https://graph.microsoft.com/Calendars.ReadWrite.Shared "
    "https://graph.microsoft.com/MailboxSettings.ReadWrite "
    "https://graph.microsoft.com/Mail.ReadWrite"
)


def _store(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    return settings, store, secretbox


def _microsoft_config(tenant="common", **overrides):
    preset = PROVIDER_PRESETS["microsoft"]
    return {
        "type": "microsoft",
        "url": "",
        "host": "",
        "port": 0,
        "security": "ssl",
        "username": "",
        "insecure_tls": False,
        "auth_method": "oauth",
        "issuer_url": preset["issuer_url"].format(tenant=tenant),
        "client_id": "microsoft-client",
        "client_registered": False,
        "scopes": preset["scopes"],
        "tenant": tenant,
        **overrides,
    }


def _microsoft_metadata(tenant="common"):
    return {
        "issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
        "authorization_endpoint": (f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"),
        "token_endpoint": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "scopes_supported": ["openid", "email", "offline_access"],
        "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
        "code_challenge_methods_supported": ["S256"],
    }


def _unsigned_id_token(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.signature"


def _create_microsoft_account(client, tenant="", client_id="microsoft-client", scopes=""):
    return client.post(
        "/accounts",
        data={
            "name": "Microsoft",
            "type": "microsoft",
            "tenant": tenant,
            "client_id": client_id,
            "scopes": scopes,
        },
    )


@pytest.mark.parametrize(("tenant", "expected"), [("", "common"), ("contoso.example", "contoso.example")])
def test_microsoft_account_save_uses_tenant_and_public_client_without_secret(tmp_path, tenant, expected):
    settings, store, _secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        response = _create_microsoft_account(client, tenant)

    assert response.status_code == 200
    account = store.list_accounts()[0]
    config = account["config"]
    assert config["tenant"] == expected
    assert config["issuer_url"] == f"https://login.microsoftonline.com/{expected}/v2.0"
    assert config["auth_method"] == "oauth"
    assert config["scopes"] == MICROSOFT_SCOPES
    assert config["client_id"] == "microsoft-client"
    assert account["secrets_enc"] is None


def test_microsoft_account_save_rejects_invalid_tenant(tmp_path):
    settings, store, _secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        response = _create_microsoft_account(client, "bad tenant!")

    assert response.status_code == 422
    assert (
        "Enter a valid Microsoft tenant: common, organizations, consumers, a tenant ID or a domain."
        in response.text
    )
    assert store.list_accounts() == []


def test_microsoft_account_rename_preserves_legacy_scopes_and_tokens(tmp_path):
    settings, store, secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        response = _create_microsoft_account(client, scopes="openid custom-resource")
        assert response.status_code == 200
        account = store.list_accounts()[0]
        account_id = account["id"]
        assert account["config"]["scopes"] == MICROSOFT_SCOPES

        legacy_scopes = (
            "openid email profile offline_access https://outlook.office.com/IMAP.AccessAsUser.All "
            "https://graph.microsoft.com/Contacts.Read https://graph.microsoft.com/Calendars.Read"
        )
        old_secrets = {
            "access_token": "old-imap",
            "refresh_token": "old-refresh",
            "expires_at": time.time() + 3600,
            "resource_tokens": {
                "graph": {
                    "access_token": "old-graph",
                    "expires_at": time.time() + 3600,
                }
            },
        }
        old_config = {
            **account["config"],
            "scopes": legacy_scopes,
        }
        store.update_account(
            account_id,
            "Microsoft",
            old_config,
            secretbox.encrypt(old_secrets),
        )
        response = client.post(
            f"/accounts/{account_id}",
            data={
                "name": "Renamed Microsoft",
                "type": "microsoft",
                "tenant": "common",
                "client_id": "microsoft-client",
                "scopes": "custom-resource",
            },
        )

    assert response.status_code == 200
    saved = store.get_account(account_id)
    assert saved["name"] == "Renamed Microsoft"
    assert saved["config"]["scopes"] == legacy_scopes
    assert secretbox.decrypt(saved["secrets_enc"]) == old_secrets


def test_microsoft_client_id_change_uses_preset_scopes_and_clears_tokens(tmp_path):
    settings, store, secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        assert _create_microsoft_account(client).status_code == 200
        account_id = store.list_accounts()[0]["id"]
        store.update_account_secrets(
            account_id,
            secretbox.encrypt(
                {
                    "access_token": "old-access",
                    "refresh_token": "old-refresh",
                    "expires_at": time.time() + 3600,
                    "resource_tokens": {
                        "graph": {
                            "access_token": "old-graph",
                            "expires_at": time.time() + 3600,
                        }
                    },
                }
            ),
        )
        response = client.post(
            f"/accounts/{account_id}",
            data={
                "name": "Microsoft",
                "type": "microsoft",
                "tenant": "common",
                "client_id": "replacement-client",
            },
        )

    assert response.status_code == 200
    saved = store.get_account(account_id)
    assert saved["config"]["client_id"] == "replacement-client"
    assert saved["config"]["scopes"] == MICROSOFT_SCOPES
    assert secretbox.decrypt(saved["secrets_enc"]) == {}


def test_microsoft_account_save_uses_default_client_id_environment_variable(tmp_path, monkeypatch):
    monkeypatch.setenv("EMAIL_SYNC_MICROSOFT_CLIENT_ID", "environment-client")
    settings, store, _secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        response = _create_microsoft_account(client, client_id="")

    assert response.status_code == 200
    assert store.list_accounts()[0]["config"]["client_id"] == "environment-client"


def test_microsoft_account_save_requires_client_id_without_environment_default(tmp_path, monkeypatch):
    monkeypatch.delenv("EMAIL_SYNC_MICROSOFT_CLIENT_ID", raising=False)
    settings, store, _secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        response = _create_microsoft_account(client, client_id="")

    assert response.status_code == 422
    assert MICROSOFT_CLIENT_REQUIRED in response.text
    assert store.list_accounts() == []


def test_microsoft_tenant_change_clears_saved_tokens(tmp_path):
    settings, store, secretbox = _store(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        assert _create_microsoft_account(client).status_code == 200
        account_id = store.list_accounts()[0]["id"]
        store.update_account_secrets(
            account_id,
            secretbox.encrypt(
                {
                    "access_token": "old-access",
                    "refresh_token": "old-refresh",
                    "expires_at": time.time() + 3600,
                }
            ),
        )

        response = client.post(
            f"/accounts/{account_id}",
            data={
                "name": "Microsoft",
                "type": "microsoft",
                "tenant": "organizations",
                "client_id": "microsoft-client",
            },
        )

    assert response.status_code == 200
    saved = store.get_account(account_id)
    assert saved["config"]["issuer_url"] == "https://login.microsoftonline.com/organizations/v2.0"
    secrets = secretbox.decrypt(saved["secrets_enc"])
    assert "access_token" not in secrets
    assert "refresh_token" not in secrets
    assert "expires_at" not in secrets


def test_microsoft_start_uses_direct_oidc_discovery_and_authorization_code_pkce(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        return httpx.Response(404)

    service = OAuthService(
        store,
        secretbox,
        redirect_uri="http://127.0.0.1:8080/oauth/callback",
        transport=httpx.MockTransport(handler),
    )
    authorization_url = service.start(account_id)
    query = parse_qs(urlsplit(authorization_url).query)

    assert requests == ["https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration"]
    assert "oauth-authorization-server" not in "\n".join(requests)
    assert urlsplit(authorization_url).path == "/common/oauth2/v2.0/authorize"
    assert query["scope"] == [MICROSOFT_SCOPES]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"][0]
    assert "access_type" not in query
    assert "prompt" not in query


def test_microsoft_start_refreshes_legacy_scopes_for_graph_consent(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    legacy_scopes = "openid email profile offline_access https://outlook.office.com/IMAP.AccessAsUser.All"
    account_id = store.create_account(
        "Microsoft",
        _microsoft_config(scopes=legacy_scopes),
        None,
    )

    def handler(request):
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        return httpx.Response(404)

    service = OAuthService(store, secretbox, transport=httpx.MockTransport(handler))
    authorization_url = service.start(account_id)

    assert parse_qs(urlsplit(authorization_url).query)["scope"] == [MICROSOFT_SCOPES]
    assert store.get_account(account_id)["config"]["scopes"] == MICROSOFT_SCOPES


def test_microsoft_start_uses_preset_client_required_error(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account("Microsoft", _microsoft_config(client_id=""), None)
    service = OAuthService(store, secretbox, transport=httpx.MockTransport(lambda _request: None))

    with pytest.raises(PermanentError, match="Microsoft sign-in needs the client ID"):
        service.start(account_id)


@pytest.mark.parametrize(
    ("username", "expected_username"),
    [("", "alice@outlook.example"), ("shared@outlook.example", "shared@outlook.example")],
)
def test_microsoft_complete_keeps_entered_username_or_uses_preferred_username(
    tmp_path, username, expected_username
):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account("Microsoft", _microsoft_config(username=username), None)
    token_requests = []

    def handler(request):
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        if str(request.url) == _microsoft_metadata()["token_endpoint"]:
            token_requests.append(request)
            assert request.headers.get("Authorization") is None
            form = dict(parse_qsl(request.content.decode()))
            assert form["client_id"] == "microsoft-client"
            assert form["grant_type"] == "authorization_code"
            assert form["scope"] == PROVIDER_PRESETS["microsoft"]["token_scopes"]["imap"]
            return httpx.Response(
                200,
                json={
                    "access_token": "microsoft-access",
                    "refresh_token": "microsoft-refresh",
                    "expires_in": 3600,
                    "id_token": _unsigned_id_token({"preferred_username": "alice@outlook.example"}),
                },
            )
        return httpx.Response(404)

    service = OAuthService(
        store,
        secretbox,
        redirect_uri="http://127.0.0.1:8080/oauth/callback",
        transport=httpx.MockTransport(handler),
    )
    authorization_url = service.start(account_id)
    state = parse_qs(urlsplit(authorization_url).query)["state"][0]
    service.complete(f"http://127.0.0.1:8080/oauth/callback?code=auth-code&state={state}")

    assert len(token_requests) == 1
    saved = store.get_account(account_id)
    assert saved["config"]["username"] == expected_username
    assert secretbox.decrypt(saved["secrets_enc"])["access_token"] == "microsoft-access"


def test_microsoft_complete_without_refresh_token_clears_resource_tokens(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account(
        "Microsoft",
        _microsoft_config(),
        secretbox.encrypt(
            {
                "access_token": "old-imap",
                "refresh_token": "old-refresh",
                "expires_at": time.time() + 3600,
                "resource_tokens": {"graph": {"access_token": "old-graph", "expires_at": time.time() + 3600}},
            }
        ),
    )

    def handler(request):
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        if str(request.url) == _microsoft_metadata()["token_endpoint"]:
            return httpx.Response(200, json={"access_token": "new-imap", "expires_in": 3600})
        return httpx.Response(404)

    service = OAuthService(store, secretbox, transport=httpx.MockTransport(handler))
    authorization_url = service.start(account_id)
    state = parse_qs(urlsplit(authorization_url).query)["state"][0]
    service.complete(f"http://127.0.0.1:8080/oauth/callback?code=auth-code&state={state}")

    secrets = secretbox.decrypt(store.get_account(account_id)["secrets_enc"])
    assert secrets["access_token"] == "new-imap"
    assert "refresh_token" not in secrets
    assert "resource_tokens" not in secrets


def test_microsoft_reauth_clears_graph_token_before_provider_refreshes(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account(
        "Microsoft",
        _microsoft_config(),
        secretbox.encrypt(
            {
                "access_token": "old-imap",
                "refresh_token": "old-refresh",
                "expires_at": time.time() + 3600,
                "resource_tokens": {"graph": {"access_token": "old-graph", "expires_at": time.time() + 3600}},
            }
        ),
    )
    forms = []

    def handler(request):
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        if str(request.url) == _microsoft_metadata()["token_endpoint"]:
            form = dict(parse_qsl(request.content.decode()))
            forms.append(form)
            if form["grant_type"] == "authorization_code":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "new-imap",
                        "refresh_token": "new-refresh",
                        "expires_in": 3600,
                    },
                )
            assert form["grant_type"] == "refresh_token"
            assert form["refresh_token"] == "new-refresh"
            assert form["scope"] == PROVIDER_PRESETS["microsoft"]["token_scopes"]["graph"]
            return httpx.Response(
                200,
                json={
                    "access_token": "new-graph",
                    "refresh_token": "rotated-refresh",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    service = OAuthService(store, secretbox, transport=transport)
    authorization_url = service.start(account_id)
    state = parse_qs(urlsplit(authorization_url).query)["state"][0]
    service.complete(f"http://127.0.0.1:8080/oauth/callback?code=auth-code&state={state}")

    signed_in_secrets = secretbox.decrypt(store.get_account(account_id)["secrets_enc"])
    assert signed_in_secrets["refresh_token"] == "new-refresh"
    assert "resource_tokens" not in signed_in_secrets

    graph_provider = TokenManager(store, secretbox, transport=transport).provider(
        account_id, resource="graph"
    )
    assert graph_provider.token() == "new-graph"
    assert [form["grant_type"] for form in forms] == ["authorization_code", "refresh_token"]
    refreshed_secrets = secretbox.decrypt(store.get_account(account_id)["secrets_enc"])
    assert refreshed_secrets["resource_tokens"]["graph"]["access_token"] == "new-graph"
    assert refreshed_secrets["refresh_token"] == "rotated-refresh"


def test_microsoft_refresh_uses_oidc_discovery(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account(
        "Microsoft",
        _microsoft_config(),
        secretbox.encrypt(
            {
                "access_token": "expired",
                "refresh_token": "microsoft-refresh",
                "expires_at": time.time() - 10,
            }
        ),
    )
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        if str(request.url) == _microsoft_metadata()["token_endpoint"]:
            assert request.headers.get("Authorization") is None
            form = dict(parse_qsl(request.content.decode()))
            assert form["client_id"] == "microsoft-client"
            assert form["grant_type"] == "refresh_token"
            return httpx.Response(200, json={"access_token": "refreshed", "expires_in": 3600})
        return httpx.Response(404)

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))

    assert manager.provider(account_id).token() == "refreshed"
    assert str(requests[0].url) == (
        "https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration"
    )
    assert all("oauth-authorization-server" not in str(request.url) for request in requests)


def test_microsoft_graph_token_is_cached_and_rejected_tokens_refresh_only_graph(tmp_path):
    _settings, store, secretbox = _store(tmp_path)
    account_id = store.create_account(
        "Microsoft",
        _microsoft_config(),
        secretbox.encrypt(
            {
                "access_token": "imap-access",
                "refresh_token": "refresh-0",
                "expires_at": time.time() + 3600,
            }
        ),
    )
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_microsoft_metadata())
        if str(request.url) == _microsoft_metadata()["token_endpoint"]:
            form = dict(parse_qsl(request.content.decode()))
            assert request.headers.get("Authorization") is None
            assert form["scope"] == PROVIDER_PRESETS["microsoft"]["token_scopes"]["graph"]
            if form["refresh_token"] == "refresh-0":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "graph-access-1",
                        "refresh_token": "refresh-1",
                        "expires_in": 3600,
                    },
                )
            assert form["refresh_token"] == "refresh-1"
            return httpx.Response(
                200,
                json={
                    "access_token": "graph-access-2",
                    "refresh_token": "refresh-2",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    graph_provider = manager.provider(account_id, resource="graph")

    assert manager.provider(account_id, resource="graph") is graph_provider
    assert manager.provider(account_id) is not graph_provider
    assert graph_provider.token() == "graph-access-1"
    assert len(requests) == 2
    assert graph_provider.token() == "graph-access-1"
    assert len(requests) == 2
    saved = secretbox.decrypt(store.get_account(account_id)["secrets_enc"])
    assert saved["access_token"] == "imap-access"
    assert saved["resource_tokens"]["graph"]["access_token"] == "graph-access-1"
    assert saved["refresh_token"] == "refresh-1"

    assert graph_provider.token(force_refresh=True, rejected_token="graph-access-1") == "graph-access-2"
    saved = secretbox.decrypt(store.get_account(account_id)["secrets_enc"])
    assert saved["access_token"] == "imap-access"
    assert saved["resource_tokens"]["graph"]["access_token"] == "graph-access-2"
    assert saved["refresh_token"] == "refresh-2"
    refresh_forms = [
        dict(parse_qsl(request.content.decode()))
        for request in requests
        if str(request.url) == _microsoft_metadata()["token_endpoint"]
    ]
    assert [form["scope"] for form in refresh_forms] == [
        PROVIDER_PRESETS["microsoft"]["token_scopes"]["graph"],
        PROVIDER_PRESETS["microsoft"]["token_scopes"]["graph"],
    ]


def test_microsoft_imap_endpoint_uses_preset_and_oauth_token_provider(tmp_path):
    settings, store, _secretbox = _store(tmp_path)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    account = store.get_account(account_id)
    accounts = {account_id: {**account, "secrets": {}}}

    class TokenManagerStub:
        def __init__(self):
            self.resources = []

        def provider(self, _account_id, resource=None):
            self.resources.append(resource)
            return object()

    token_manager = TokenManagerStub()
    endpoint = resolve_endpoint(Endpoint("imap", account_id=account_id), accounts, token_manager)

    assert (endpoint.host, endpoint.port, endpoint.security) == ("outlook.office365.com", 993, "ssl")
    assert endpoint.token_provider is not None
    assert token_manager.resources == ["imap"]
    graph = resolve_endpoint(Endpoint("graph", account_id=account_id), accounts, token_manager)
    assert graph.url == "https://graph.microsoft.com/v1.0"
    assert graph.token_provider is not None
    assert token_manager.resources == ["imap", "graph"]
    assert PROVIDER_PRESETS["microsoft"]["token_scopes"]["graph_settings"] == (
        "https://graph.microsoft.com/MailboxSettings.ReadWrite "
        "https://graph.microsoft.com/Mail.ReadWrite offline_access"
    )
    settings = resolve_endpoint(Endpoint("graph_settings", account_id=account_id), accounts, token_manager)
    assert settings.url == "https://graph.microsoft.com/v1.0"
    assert settings.token_provider is not None
    assert token_manager.resources == ["imap", "graph", "graph_settings"]


@pytest.mark.parametrize("endpoint_type", ("jmap", "carddav", "gmail"))
def test_microsoft_account_rejects_non_imap_endpoints(tmp_path, endpoint_type):
    _settings, store, _secretbox = _store(tmp_path)
    account_id = store.create_account("Microsoft", _microsoft_config(), None)
    account = store.get_account(account_id)
    accounts = {account_id: {**account, "secrets": {}}}
    message = (
        f"Account 'Microsoft' is a Microsoft 365 / Outlook account and can't be used for "
        f"{endpoint_type.upper()}"
    )

    with pytest.raises(PermanentError, match=re.escape(message)):
        resolve_endpoint(Endpoint(endpoint_type, account_id=account_id), accounts, object())


def test_graph_account_compatibility_requires_microsoft_preset():
    google_account = {
        "name": "Google",
        "config": {"type": "google", "auth_method": "oauth"},
    }
    microsoft_account = {
        "name": "Microsoft",
        "config": {"type": "microsoft", "auth_method": "oauth"},
    }
    plain_account = {"name": "Plain", "config": {"type": "imap", "auth_method": "password"}}
    endpoint = Endpoint("graph")

    assert check_account_compat(endpoint, microsoft_account) is None
    assert check_account_compat(endpoint, google_account) == (
        "Account 'Google' is a Google account and can't be used for GRAPH"
    )
    assert check_account_compat(endpoint, plain_account) == (
        "Account 'Plain' can't be used for Microsoft 365 / Outlook contacts and calendars; "
        "choose a Microsoft 365 / Outlook account"
    )


def test_graph_settings_account_compatibility_requires_microsoft_and_rejects_delegated_act_as():
    microsoft_account = {
        "name": "Microsoft",
        "config": {"type": "microsoft", "auth_method": "oauth"},
    }
    google_account = {
        "name": "Google",
        "config": {"type": "google", "auth_method": "oauth"},
    }

    assert check_account_compat(Endpoint("graph_settings"), microsoft_account) is None
    assert check_account_compat(Endpoint("graph_settings"), google_account) == (
        "Account 'Google' is not compatible with Microsoft 365 settings; "
        "use a Microsoft 365 OAuth or app-only account."
    )
    assert check_account_compat(
        Endpoint("graph_settings", act_as="shared@example.test"),
        microsoft_account,
    ) == (
        "Microsoft 365 shared-mailbox settings need an app-only account "
        "(Graph has no delegated permission for another mailbox's settings)."
    )

    app_account = {
        "name": "Microsoft app",
        "config": {
            "type": "microsoft_app",
            "auth_method": "client_credentials",
            "admin_mode": "microsoft",
        },
    }
    assert (
        check_account_compat(
            Endpoint("graph_settings", act_as="shared@example.test"),
            app_account,
        )
        is None
    )
    assert check_account_compat(Endpoint("graph_settings"), app_account) == (
        "Account 'Microsoft app' has admin access; enter the mailbox to act as."
    )
