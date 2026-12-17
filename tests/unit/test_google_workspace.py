import base64
import html
import json
import time
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from emailsync.accounts import check_account_compat, resolve_endpoint
from emailsync.config import Settings
from emailsync.connectors.imap import ImapConnection
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError
from emailsync.jobs.manager import JobManager
from emailsync.oauth import (
    GOOGLE_SERVICE_ACCOUNT_TOKEN_URL,
    TokenManager,
    _service_account_assertion,
)
from emailsync.options import Endpoint
from emailsync.providers import (
    GOOGLE_WORKSPACE_ADMIN_SCOPES,
    GOOGLE_WORKSPACE_ENDPOINTS,
    GOOGLE_WORKSPACE_SCOPES,
)
from emailsync.web.app import create_app


@pytest.fixture
def service_account_key():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_info = {
        "type": "service_account",
        "client_email": "migrator@example.iam.gserviceaccount.com",
        "client_id": "1234567890",
        "private_key_id": "private-key-1",
        "private_key": private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode(),
    }
    return private_key, key_info


def _store(tmp_path, key_info):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    config = {
        "type": "google_workspace",
        "username": key_info["client_email"],
        "sa_client_id": key_info["client_id"],
        "auth_method": "service_account",
        "admin_mode": "google",
    }
    account_id = store.create_account(
        "Workspace admin",
        config,
        secretbox.encrypt({"service_account_key": json.dumps(key_info)}),
    )
    return store, secretbox, account_id


def _account_web_client(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    return store, secretbox, TestClient(create_app(settings, store))


def _decode_segment(segment):
    padded = segment + "=" * (-len(segment) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def test_service_account_assertion_has_required_claims_and_valid_signature(service_account_key):
    private_key, key_info = service_account_key

    assertion = _service_account_assertion(
        key_info,
        "user@example.com",
        GOOGLE_WORKSPACE_SCOPES["imap"],
        1_700_000_000,
    )
    header_segment, claims_segment, signature_segment = assertion.split(".")
    header = _decode_segment(header_segment)
    claims = _decode_segment(claims_segment)

    assert header == {
        "alg": "RS256",
        "typ": "JWT",
        "kid": key_info["private_key_id"],
    }
    assert claims == {
        "iss": key_info["client_email"],
        "sub": "user@example.com",
        "scope": GOOGLE_WORKSPACE_SCOPES["imap"],
        "aud": GOOGLE_SERVICE_ACCOUNT_TOKEN_URL,
        "iat": 1_700_000_000,
        "exp": 1_700_003_600,
    }
    private_key.public_key().verify(
        base64.urlsafe_b64decode(signature_segment + "=" * (-len(signature_segment) % 4)),
        f"{header_segment}.{claims_segment}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_service_account_provider_posts_assertion_and_caches_token(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    requests = []

    def handler(request):
        requests.append(request)
        assert str(request.url) == GOOGLE_SERVICE_ACCOUNT_TOKEN_URL
        body = parse_qs(request.content.decode())
        assert body["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
        claims = _decode_segment(body["assertion"][0].split(".")[1])
        assert claims["sub"] == "alice@example.com"
        assert claims["scope"] == GOOGLE_WORKSPACE_SCOPES["imap"]
        return httpx.Response(200, json={"access_token": "access-1", "expires_in": 3600})

    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(handler),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    assert provider.token() == "access-1"
    assert provider.token() == "access-1"
    assert len(requests) == 1
    assert secretbox.decrypt(store.get_account(account_id)["secrets_enc"])[
        "service_account_key"
    ] == json.dumps(key_info)


def test_service_account_token_cache_is_separate_by_subject_and_scope(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    claims_seen = []

    def handler(request):
        body = parse_qs(request.content.decode())
        claims_seen.append(_decode_segment(body["assertion"][0].split(".")[1]))
        return httpx.Response(200, json={"access_token": f"access-{len(claims_seen)}"})

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    first = manager.service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])
    same_subject_different_scope = manager.service_account_provider(
        account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["carddav"]
    )
    different_subject = manager.service_account_provider(
        account_id, "bob@example.com", GOOGLE_WORKSPACE_SCOPES["imap"]
    )

    assert first.token() == "access-1"
    assert first.token() == "access-1"
    assert same_subject_different_scope.token() == "access-2"
    assert different_subject.token() == "access-3"
    assert [(item["sub"], item["scope"]) for item in claims_seen] == [
        ("alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"]),
        ("alice@example.com", GOOGLE_WORKSPACE_SCOPES["carddav"]),
        ("bob@example.com", GOOGLE_WORKSPACE_SCOPES["imap"]),
    ]


def test_service_account_provider_refreshes_near_expiry_and_after_rejection(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    requests = []

    def handler(_request):
        requests.append(_request)
        return httpx.Response(200, json={"access_token": f"access-{len(requests)}"})

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    provider = manager.service_account_provider(
        account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["gmail"]
    )

    assert provider.token() == "access-1"
    cache_key = (account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["gmail"])
    manager._service_account_tokens[cache_key]["expires_at"] = time.time() + 59
    assert provider.token() == "access-2"
    assert provider.token(force_refresh=True, rejected_token="access-2") == "access-3"
    assert provider.token(force_refresh=True, rejected_token="access-2") == "access-3"
    assert len(requests) == 3


@pytest.mark.parametrize(
    ("field", "replacement_value"),
    [("private_key_id", "private-key-2"), ("client_email", "rotated@example.com")],
)
def test_replaced_service_account_key_invalidates_cached_token(
    tmp_path, service_account_key, field, replacement_value
):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    requests = []

    def handler(_request):
        requests.append(_request)
        return httpx.Response(200, json={"access_token": f"access-{len(requests)}"})

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    provider = manager.service_account_provider(
        account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"]
    )
    assert provider.token() == "access-1"

    replacement = {**key_info, field: replacement_value}
    store.update_account_secrets(
        account_id,
        secretbox.encrypt({"service_account_key": json.dumps(replacement)}),
    )

    assert provider.token() == "access-2"
    assert len(requests) == 2


@pytest.mark.parametrize("error", ["unauthorized_client", "access_denied"])
def test_service_account_dwd_errors_include_setup_guidance_without_key(tmp_path, service_account_key, error):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)

    def handler(_request):
        return httpx.Response(400, json={"error": error})

    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(handler),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    with pytest.raises(AuthError) as exc_info:
        provider.token()
    message = str(exc_info.value)
    assert "1234567890" in message
    assert all(scope in message for scope in GOOGLE_WORKSPACE_ADMIN_SCOPES)
    assert key_info["private_key"] not in message


def test_service_account_invalid_grant_preserves_description(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)

    def handler(_request):
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "User is suspended"},
        )

    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(handler),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    with pytest.raises(AuthError, match="alice@example.com: User is suspended"):
        provider.token()


def test_service_account_http_503_is_transient(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(lambda _request: httpx.Response(503)),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    with pytest.raises(TransientError, match="HTTP 503"):
        provider.token()


def test_service_account_http_429_is_throttled_without_a_retry_hint(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(lambda _request: httpx.Response(429)),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    with pytest.raises(ThrottledError, match="HTTP 429") as caught:
        provider.token()
    assert caught.value.retry_after is None


def test_service_account_transport_failure_is_transient(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)

    def handler(request):
        raise httpx.ConnectError("offline", request=request)

    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(handler),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    with pytest.raises(TransientError, match="request failed"):
        provider.token()


def test_service_account_missing_access_token_is_permanent(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])

    with pytest.raises(PermanentError, match="did not include an access token"):
        provider.token()


def test_missing_service_account_raises_auth_error(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
    ).service_account_provider(account_id, "alice@example.com", GOOGLE_WORKSPACE_SCOPES["imap"])
    store.delete_account(account_id)

    with pytest.raises(AuthError, match=f"Saved account {account_id} no longer exists"):
        provider.token()


def test_google_workspace_endpoint_resolution_uses_dwd_scopes_and_targets(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    account = store.get_account(account_id)
    account["secrets"] = secretbox.decrypt(account["secrets_enc"])
    accounts = {account_id: account}
    calls = []

    class TokenManagerStub:
        def service_account_provider(self, *args):
            calls.append(args)
            return object()

    for endpoint_type in ("gmail", "imap", "gmail_api", "carddav", "caldav"):
        endpoint = resolve_endpoint(
            Endpoint(endpoint_type, account_id=account_id, act_as="User@Example.com"),
            accounts,
            TokenManagerStub(),
        )
        expected = GOOGLE_WORKSPACE_ENDPOINTS[endpoint_type]
        for field, value in expected.items():
            assert getattr(endpoint, field) == value
        assert endpoint.username == "User@Example.com"
        assert endpoint.insecure_tls is False
        assert endpoint.password == endpoint.token == ""
        assert endpoint.login_username == endpoint.authzid == ""
        assert endpoint.google_workspace is True
        assert endpoint.token_provider is not None
        assert calls[-1] == (
            account_id,
            "User@Example.com",
            GOOGLE_WORKSPACE_SCOPES[endpoint_type],
        )


@pytest.mark.parametrize("endpoint_type", ["graph", "jmap"])
def test_google_workspace_rejects_unsupported_endpoint_types(tmp_path, service_account_key, endpoint_type):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    account = store.get_account(account_id)
    account["secrets"] = secretbox.decrypt(account["secrets_enc"])

    with pytest.raises(PermanentError, match=f"can't be used for {endpoint_type.upper()}"):
        resolve_endpoint(
            Endpoint(endpoint_type, account_id=account_id, act_as="alice@example.com"),
            {account_id: account},
            object(),
        )


def test_google_workspace_requires_act_as_and_token_manager(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    account = store.get_account(account_id)
    account["secrets"] = secretbox.decrypt(account["secrets_enc"])
    accounts = {account_id: account}

    assert "enter the mailbox to act as" in check_account_compat(
        Endpoint("imap", account_id=account_id), account
    )
    with pytest.raises(PermanentError, match="enter the mailbox to act as"):
        resolve_endpoint(Endpoint("imap", account_id=account_id), accounts, object())
    with pytest.raises(AuthError, match="service-account access .* unavailable"):
        resolve_endpoint(
            Endpoint("imap", account_id=account_id, act_as="alice@example.com"),
            accounts,
        )


@pytest.mark.parametrize("act_as", ["bad mailbox@example.com", "bad%mailbox@example.com", "a" * 255])
def test_google_workspace_rejects_invalid_act_as(tmp_path, service_account_key, act_as):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    account = store.get_account(account_id)
    account["secrets"] = secretbox.decrypt(account["secrets_enc"])

    with pytest.raises(PermanentError, match="Act as mailbox"):
        resolve_endpoint(
            Endpoint("imap", account_id=account_id, act_as=act_as),
            {account_id: account},
            object(),
        )


@pytest.mark.parametrize(
    "config",
    [
        {
            "type": "google_workspace",
            "auth_method": "service_account",
            "admin_mode": "",
        },
        {
            "type": "imap",
            "auth_method": "password",
            "admin_mode": "google",
        },
        {
            "type": "google_workspace",
            "auth_method": "oauth",
            "admin_mode": "google",
        },
    ],
)
def test_google_admin_mode_rejects_incompatible_account_config(config):
    account = {"name": "Bad account", "config": config}

    assert "unsupported admin access mode" in check_account_compat(
        Endpoint("imap", act_as="alice@example.com"),
        account,
    )


def test_workspace_account_saves_encrypted_key_and_renders_only_dwd_details(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, client = _account_web_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Workspace",
                "type": "google_workspace",
                "auth_method": "oauth",
                "admin_mode": "stalwart",
                "master_separator": "%",
                "host": "ignored.example.test",
                "url": "https://ignored.example.test",
                "port": "993",
                "username": "ignored@example.test",
                "issuer_url": "https://ignored.example.test",
                "client_id": "ignored-client-id",
                "scopes": "ignored-scope",
                "password": "ignored-password",
                "token": "ignored-token",
                "client_secret": "ignored-client-secret",
                "service_account_key": json.dumps(key_info),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        account_id = int(response.headers["location"].rsplit("/", 1)[-1])
        saved = store.get_account(account_id)
        saved_secret = secretbox.decrypt(saved["secrets_enc"])
        assert saved["config"]["type"] == "google_workspace"
        assert saved["config"]["auth_method"] == "service_account"
        assert saved["config"]["admin_mode"] == "google"
        assert saved["config"]["username"] == key_info["client_email"]
        assert saved["config"]["sa_client_id"] == key_info["client_id"]
        assert saved["config"]["client_id"] == ""
        assert saved["config"]["host"] == saved["config"]["url"] == ""
        assert saved["config"]["port"] == 0
        assert saved["config"]["scopes"] == saved["config"]["issuer_url"] == ""
        assert saved_secret == {"service_account_key": json.dumps(key_info)}
        assert json.dumps(key_info) not in saved["secrets_enc"]

        edit_page = client.get(f"/accounts/{account_id}")
        assert "Key saved; leave blank to keep it" in edit_page.text
        assert key_info["private_key"] not in edit_page.text
        assert json.dumps(key_info) not in edit_page.text
        assert key_info["client_id"] in edit_page.text
        assert ", ".join(GOOGLE_WORKSPACE_ADMIN_SCOPES) in edit_page.text

        accounts_page = client.get("/accounts")
        assert "Service account key saved" in accounts_page.text
        job_form = client.get("/jobs/new")
        assert 'data-admin-mode="google"' in job_form.text


@pytest.mark.parametrize(
    ("raw_key", "expected_error"),
    [
        ("{ invalid", "valid service account JSON key"),
        (json.dumps({"type": "user"}), "type 'service_account'"),
        (
            json.dumps(
                {
                    "type": "service_account",
                    "client_email": "service@example.test",
                    "client_id": "123",
                    "private_key_id": "key",
                    "private_key": "not a key",
                }
            ),
            "valid RSA private key",
        ),
        ("", "Paste the service account's JSON key."),
    ],
)
def test_workspace_account_rejects_invalid_or_missing_key(tmp_path, raw_key, expected_error):
    _store, _secretbox, client = _account_web_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Workspace",
                "type": "google_workspace",
                "service_account_key": raw_key,
            },
        )

    assert response.status_code == 422
    assert expected_error in html.unescape(response.text)


def test_workspace_account_blank_edit_keeps_key_and_switching_type_drops_it(tmp_path, service_account_key):
    _, key_info = service_account_key
    store, secretbox, client = _account_web_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Workspace",
                "type": "google_workspace",
                "service_account_key": json.dumps(key_info),
            },
            follow_redirects=False,
        )
        account_id = int(response.headers["location"].rsplit("/", 1)[-1])
        saved_key = secretbox.decrypt(store.get_account(account_id)["secrets_enc"])
        edit_response = client.post(
            f"/accounts/{account_id}",
            data={
                "name": "Workspace",
                "type": "google_workspace",
                "service_account_key": "",
            },
            follow_redirects=False,
        )
        assert edit_response.status_code == 303
        assert secretbox.decrypt(store.get_account(account_id)["secrets_enc"]) == saved_key

        changed = client.post(
            f"/accounts/{account_id}",
            data={
                "name": "Regular IMAP",
                "type": "imap",
                "host": "imap.example.test",
                "username": "user@example.test",
                "auth_method": "password",
                "admin_mode": "",
            },
            follow_redirects=False,
        )
        assert changed.status_code == 303
        assert secretbox.decrypt(store.get_account(account_id)["secrets_enc"]) == {}


def test_google_admin_mode_cannot_be_selected_for_non_workspace_account(tmp_path):
    _store, _secretbox, client = _account_web_client(tmp_path)
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Invalid Google admin",
                "type": "imap",
                "host": "imap.example.test",
                "auth_method": "password",
                "admin_mode": "google",
            },
        )

    assert response.status_code == 422
    assert "Unsupported admin access mode" in response.text


def test_bulk_preview_and_creation_accept_workspace_admin_account(tmp_path, service_account_key):
    _, key_info = service_account_key
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    workspace_id = store.create_account(
        "Workspace",
        {
            "type": "google_workspace",
            "username": key_info["client_email"],
            "sa_client_id": key_info["client_id"],
            "auth_method": "service_account",
            "admin_mode": "google",
        },
        secretbox.encrypt({"service_account_key": json.dumps(key_info)}),
    )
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
        "name": "Workspace migration",
        "users": "source@example.test -> destination@example.test",
        "mail_source_type": "imap",
        "mail_source_account_id": str(workspace_id),
        "mail_dest_type": "imap",
        "mail_dest_account_id": str(stalwart_id),
        "workers": "1",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        assert preview.status_code == 200
        assert "Workspace migration: source@example.test → destination@example.test" in preview.text
        assert store.list_jobs() == []
        created = client.post("/jobs/bulk", data={**form, "confirm": "1"}, follow_redirects=False)

    assert created.status_code == 303
    job = store.list_jobs()[0]
    endpoints = job["config"]["endpoints"]["mail"]
    assert endpoints["source"]["act_as"] == "source@example.test"
    assert endpoints["dest"]["act_as"] == "destination@example.test"
    assert job["config"]["options"]["dry_run"] is True


def test_google_workspace_imap_xoauth2_uses_act_as_username(tmp_path, service_account_key, monkeypatch):
    _, key_info = service_account_key
    store, secretbox, account_id = _store(tmp_path, key_info)
    account = store.get_account(account_id)
    account["secrets"] = secretbox.decrypt(account["secrets_enc"])

    class TokenProvider:
        def token(self):
            return "service-account-access"

    class TokenManagerStub:
        def __init__(self):
            self.provider = TokenProvider()
            self.args = None

        def service_account_provider(self, *args):
            self.args = args
            return self.provider

    class FakeOAuthImapClient:
        last = None

        def __init__(self, *_args, **_kwargs):
            self.normalise_times = True
            self.oauth_args = None
            type(self).last = self

        def capabilities(self):
            return ["AUTH=XOAUTH2"]

        def oauth2_login(self, *args, **kwargs):
            self.oauth_args = (args, kwargs)

        def shutdown(self):
            pass

    token_manager = TokenManagerStub()
    monkeypatch.setattr("emailsync.connectors.imap.IMAPClient", FakeOAuthImapClient)
    endpoint = resolve_endpoint(
        Endpoint("imap", account_id=account_id, act_as="alice@example.com"),
        {account_id: account},
        token_manager,
    )

    ImapConnection(endpoint).connect()

    assert token_manager.args == (
        account_id,
        "alice@example.com",
        GOOGLE_WORKSPACE_SCOPES["imap"],
    )
    assert FakeOAuthImapClient.last.oauth_args == (
        ("alice@example.com", "service-account-access"),
        {"mech": "XOAUTH2"},
    )
