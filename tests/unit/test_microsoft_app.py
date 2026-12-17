import base64
import html
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from emailsync.accounts import check_account_compat, resolve_endpoint
from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.dav.graph_source import GraphSource
from emailsync.db import Store
from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError
from emailsync.jobs.manager import JobManager
from emailsync.oauth import MICROSOFT_APP_TOKEN_URL, TokenManager, microsoft_client_assertion
from emailsync.options import Endpoint
from emailsync.providers import MICROSOFT_APP_ENDPOINTS, MICROSOFT_APP_SCOPES
from emailsync.web.app import create_app

TENANT = "contoso.onmicrosoft.com"
CLIENT_ID = "microsoft-app-client-id"
CLIENT_SECRET = "private-app-secret"


class TokenProvider:
    def token(self, **_kwargs):
        return "graph-token"


def _system(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    return settings, store, secretbox


def _create_app_account(store, secretbox, tenant=TENANT, client_id=CLIENT_ID, client_secret=CLIENT_SECRET):
    return store.create_account(
        "Microsoft app",
        {
            "type": "microsoft_app",
            "tenant": tenant,
            "app_client_id": client_id,
            "auth_method": "client_credentials",
            "admin_mode": "microsoft",
        },
        secretbox.encrypt({"app_client_secret": client_secret}),
    )


def _certificate_pair(key_size=2048, valid_days=365):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    now = datetime.now(UTC).replace(tzinfo=None)
    not_after = now + timedelta(days=valid_days)
    not_before = min(now - timedelta(minutes=1), not_after - timedelta(days=365))
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "email-sync test")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .sign(private_key, hashes.SHA256())
    )
    certificate_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return certificate, certificate_pem, key_pem


def _create_certificate_app_account(store, secretbox, certificate, certificate_pem, key_pem):
    expires = certificate.not_valid_after_utc.isoformat().replace("+00:00", "Z")
    return store.create_account(
        "Microsoft certificate app",
        {
            "type": "microsoft_app",
            "tenant": TENANT,
            "app_client_id": CLIENT_ID,
            "auth_method": "client_credentials",
            "admin_mode": "microsoft",
            "app_credential": "certificate",
            "app_certificate_pem": certificate_pem,
            "app_certificate_thumbprint": certificate.fingerprint(hashes.SHA1()).hex().upper(),
            "app_certificate_expires": expires,
        },
        secretbox.encrypt({"app_certificate_key": key_pem}),
    )


def _microsoft_app_form(**overrides):
    form = {
        "name": "Production app",
        "type": "microsoft_app",
        "tenant": TENANT,
        "app_client_id": CLIENT_ID,
        "app_client_secret": "",
        "app_credential": "secret",
    }
    form.update(overrides)
    return form


def _response(request, payload, status=200):
    return httpx.Response(status, json=payload, request=request)


def test_microsoft_app_endpoint_and_scope_configuration():
    assert MICROSOFT_APP_ENDPOINTS == {
        "imap": {"host": "outlook.office365.com", "port": 993, "security": "ssl"},
        "graph": {"url": "https://graph.microsoft.com/v1.0"},
        "graph_settings": {"url": "https://graph.microsoft.com/v1.0"},
    }
    assert MICROSOFT_APP_SCOPES == {
        "imap": "https://outlook.office365.com/.default",
        "graph": "https://graph.microsoft.com/.default",
        "graph_settings": "https://graph.microsoft.com/.default",
    }


def test_app_token_request_uses_client_credentials_and_caches_per_scope(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    requests = []

    def handler(request):
        requests.append(request)
        return _response(request, {"access_token": f"token-{len(requests)}", "expires_in": 3600})

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    imap = manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"])
    graph = manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["graph"])

    assert imap.token() == "token-1"
    assert imap.token() == "token-1"
    assert graph.token() == "token-2"
    assert len(requests) == 2
    for request, scope in zip(
        requests,
        (MICROSOFT_APP_SCOPES["imap"], MICROSOFT_APP_SCOPES["graph"]),
        strict=False,
    ):
        assert str(request.url) == (
            "https://login.microsoftonline.com/contoso.onmicrosoft.com/oauth2/v2.0/token"
        )
        assert parse_qs(request.content.decode()) == {
            "grant_type": ["client_credentials"],
            "client_id": [CLIENT_ID],
            "client_secret": [CLIENT_SECRET],
            "scope": [scope],
        }
    assert CLIENT_SECRET not in repr(manager._app_tokens)


def test_microsoft_client_assertion_has_expected_claims_header_and_pss_signature():
    certificate, certificate_pem, key_pem = _certificate_pair()
    issued_at = 1_700_000_000
    assertion = microsoft_client_assertion(TENANT, CLIENT_ID, certificate_pem, key_pem, issued_at)
    encoded_header, encoded_claims, encoded_signature = assertion.split(".")

    def decode(segment):
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))

    header = json.loads(decode(encoded_header))
    claims = json.loads(decode(encoded_claims))
    assert header == {
        "alg": "PS256",
        "typ": "JWT",
        "x5t#S256": base64.urlsafe_b64encode(certificate.fingerprint(hashes.SHA256())).rstrip(b"=").decode(),
    }
    assert set(claims) == {"aud", "iss", "sub", "jti", "nbf", "iat", "exp"}
    assert claims["aud"] == MICROSOFT_APP_TOKEN_URL.format(tenant=TENANT)
    assert claims["iss"] == claims["sub"] == CLIENT_ID
    assert uuid.UUID(claims["jti"]).version == 4
    assert claims["nbf"] == claims["iat"] == issued_at
    assert claims["exp"] - claims["iat"] == 600
    certificate.public_key().verify(
        decode(encoded_signature),
        f"{encoded_header}.{encoded_claims}".encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
        hashes.SHA256(),
    )


def test_app_token_certificate_mode_posts_assertion_without_client_secret(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    certificate, certificate_pem, key_pem = _certificate_pair()
    account_id = _create_certificate_app_account(store, secretbox, certificate, certificate_pem, key_pem)
    requests = []

    def handler(request):
        requests.append(request)
        return _response(request, {"access_token": "certificate-token", "expires_in": 3600})

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    assert manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["graph"]).token() == (
        "certificate-token"
    )
    [request] = requests
    assert str(request.url) == MICROSOFT_APP_TOKEN_URL.format(tenant=TENANT)
    body = parse_qs(request.content.decode())
    assert set(body) == {
        "grant_type",
        "client_id",
        "scope",
        "client_assertion_type",
        "client_assertion",
    }
    assert body["grant_type"] == ["client_credentials"]
    assert body["client_id"] == [CLIENT_ID]
    assert body["scope"] == [MICROSOFT_APP_SCOPES["graph"]]
    assert body["client_assertion_type"] == ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"]
    assert body["client_assertion"]


def test_app_token_certificate_error_has_actionable_message(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    certificate, certificate_pem, key_pem = _certificate_pair()
    account_id = _create_certificate_app_account(store, secretbox, certificate, certificate_pem, key_pem)
    manager = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(
            lambda request: _response(
                request,
                {
                    "error": "invalid_client",
                    "error_description": "AADSTS700027: The certificate is invalid.",
                },
                400,
            )
        ),
    )

    with pytest.raises(AuthError) as exc_info:
        manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["graph"]).token()
    assert str(exc_info.value) == (
        "Certificate rejected or expired: upload this account's certificate to the Entra app "
        "(Certificates & secrets), or generate a new one."
    )


def test_app_token_provider_refreshes_near_expiry_and_after_rejection(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    requests = []

    def handler(request):
        requests.append(request)
        expires_in = 30 if len(requests) == 1 else 3600
        return _response(
            request,
            {"access_token": f"token-{len(requests)}", "expires_in": expires_in},
        )

    provider = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(handler),
    ).app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"])

    assert provider.token() == "token-1"
    assert provider.token() == "token-2"
    assert provider.token(force_refresh=True, rejected_token="token-2") == "token-3"
    assert provider.token(force_refresh=True, rejected_token="token-2") == "token-3"
    assert len(requests) == 3


@pytest.mark.parametrize(
    ("changed_field", "replacement"),
    [
        ("tenant", "new-tenant.example"),
        ("app_client_id", "replacement-app-client"),
        ("app_client_secret", "replacement-secret"),
    ],
)
def test_changed_app_identity_invalidates_token_cache(tmp_path, changed_field, replacement):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    requests = []

    def handler(request):
        requests.append(request)
        return _response(request, {"access_token": f"token-{len(requests)}", "expires_in": 3600})

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    provider = manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"])
    assert provider.token() == "token-1"

    account = store.get_account(account_id)
    if changed_field == "app_client_secret":
        store.update_account_secrets(
            account_id,
            secretbox.encrypt({"app_client_secret": replacement}),
        )
    else:
        config = account["config"]
        config[changed_field] = replacement
        store.update_account_config(account_id, account["name"], config)

    assert provider.token() == "token-2"
    assert len(requests) == 2
    request_form = parse_qs(requests[1].content.decode())
    if changed_field == "app_client_secret":
        assert request_form["client_secret"] == [replacement]
    elif changed_field == "app_client_id":
        assert request_form["client_id"] == [replacement]
    else:
        assert str(requests[1].url) == MICROSOFT_APP_TOKEN_URL.format(tenant=replacement)


@pytest.mark.parametrize(
    ("status", "payload", "error_type", "message"),
    [
        (
            400,
            {"error": "invalid_client", "error_description": "bad app credentials"},
            AuthError,
            "Microsoft rejected the app's client ID or secret for tenant contoso.onmicrosoft.com",
        ),
        (
            400,
            {
                "error": "invalid_scope",
                "error_description": "Application permission is missing\nTrace ID: ignored",
            },
            AuthError,
            "Application permission is missing",
        ),
        (400, {"error": "invalid_request"}, AuthError, "invalid_request"),
        (429, {}, ThrottledError, "HTTP 429"),
        (503, {}, TransientError, "HTTP 503"),
        (200, {"token_type": "Bearer"}, PermanentError, "did not include an access token"),
    ],
)
def test_app_token_error_mapping(tmp_path, status, payload, error_type, message):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    manager = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(lambda request: _response(request, payload, status)),
    )

    with pytest.raises(error_type, match=message) as error:
        manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"]).token()

    assert CLIENT_SECRET not in str(error.value)


def test_app_token_transport_error_is_transient(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)

    def handler(request):
        raise httpx.ConnectError("offline", request=request)

    manager = TokenManager(store, secretbox, transport=httpx.MockTransport(handler))
    with pytest.raises(TransientError, match="token request failed"):
        manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"]).token()


def test_app_token_429_honors_retry_after(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    manager = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(429, headers={"Retry-After": "7"}, request=request)
        ),
    )

    with pytest.raises(ThrottledError) as caught:
        manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"]).token()

    assert caught.value.retry_after == 7


def test_app_token_error_redacts_client_secret_from_error_description(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    manager = TokenManager(
        store,
        secretbox,
        transport=httpx.MockTransport(
            lambda request: _response(
                request,
                {"error": "invalid_scope", "error_description": f"Refused {CLIENT_SECRET}"},
                400,
            )
        ),
    )

    with pytest.raises(AuthError) as error:
        manager.app_token_provider(account_id, MICROSOFT_APP_SCOPES["imap"]).token()

    assert CLIENT_SECRET not in str(error.value)


@pytest.mark.parametrize("endpoint_type", ("imap", "graph", "graph_settings"))
def test_microsoft_app_endpoint_resolution_targets_mailbox_and_scope(tmp_path, endpoint_type):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    provider = object()

    class Manager:
        def __init__(self):
            self.requested = []

        def app_token_provider(self, got_account_id, scope):
            self.requested.append((got_account_id, scope))
            return provider

    manager = Manager()
    endpoint = resolve_endpoint(
        Endpoint(endpoint_type, account_id=account_id, act_as="alice@example.com"),
        {
            account_id: {
                **store.get_account(account_id),
                "secrets": secretbox.decrypt(store.get_account(account_id)["secrets_enc"]),
            }
        },
        manager,
        write=endpoint_type in ("graph", "graph_settings"),
    )

    assert endpoint.username == "alice@example.com"
    assert endpoint.password == endpoint.token == ""
    assert endpoint.login_username == endpoint.authzid == ""
    assert endpoint.token_provider is provider
    assert manager.requested == [(account_id, MICROSOFT_APP_SCOPES[endpoint_type])]
    assert endpoint.insecure_tls is False
    assert endpoint.microsoft_app_only is True
    assert "microsoft_app_only" not in endpoint.to_dict()
    for field, value in MICROSOFT_APP_ENDPOINTS[endpoint_type].items():
        assert getattr(endpoint, field) == value


@pytest.mark.parametrize("endpoint_type", ("carddav", "caldav", "jmap"))
def test_microsoft_app_rejects_unsupported_endpoint_types(tmp_path, endpoint_type):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    account = store.get_account(account_id)

    error = check_account_compat(Endpoint(endpoint_type, act_as="alice@example.com"), account)

    assert "can't be used for" in error
    assert endpoint_type.upper() in error


def test_microsoft_app_requires_act_as_and_token_manager(tmp_path):
    _settings, store, secretbox = _system(tmp_path)
    account_id = _create_app_account(store, secretbox)
    account = store.get_account(account_id)
    account["secrets"] = secretbox.decrypt(account["secrets_enc"])

    assert check_account_compat(Endpoint("imap"), account) == (
        "Account 'Microsoft app' has admin access; enter the mailbox to act as."
    )
    with pytest.raises(PermanentError, match="enter the mailbox to act as"):
        resolve_endpoint(Endpoint("imap", account_id=account_id), {account_id: account})
    with pytest.raises(AuthError, match="Microsoft app-only access.*unavailable"):
        resolve_endpoint(
            Endpoint("imap", account_id=account_id, act_as="alice@example.com"),
            {account_id: account},
        )


@pytest.mark.parametrize(
    "config",
    [
        {"type": "microsoft_app", "auth_method": "client_credentials", "admin_mode": ""},
        {"type": "microsoft_app", "auth_method": "oauth", "admin_mode": "microsoft"},
        {"type": "microsoft", "auth_method": "oauth", "admin_mode": "microsoft"},
    ],
)
def test_microsoft_app_requires_matching_type_auth_and_admin_mode(config):
    assert "unsupported admin access mode" in check_account_compat(
        Endpoint("imap", act_as="alice@example.com"),
        {"name": "Invalid Microsoft account", "config": config},
    )


def test_graph_source_uses_act_as_for_contact_probe_scopes_and_items():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        return _response(request, {"value": []})

    endpoint = Endpoint("graph", act_as="alice@example.com")
    endpoint.token_provider = TokenProvider()
    source = GraphSource(endpoint, "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        [scope] = source.scopes()
        assert scope.collection["href"] == "/users/alice@example.com/contacts"
        assert source.items(scope) == []
        assert [request.url.path for request in requests] == [
            "/v1.0/users/alice@example.com/contactFolders",
            "/v1.0/users/alice@example.com/contactFolders",
            "/v1.0/users/alice@example.com/contacts",
        ]
        assert parse_qs(requests[0].url.query.decode()) == {"$top": ["1"], "$select": ["id"]}
    finally:
        source.close()


@pytest.mark.parametrize(
    ("act_as", "message"),
    [
        (
            "alice@example.com",
            "Microsoft Graph found no user 'alice@example.com'. For contacts and calendars, Act as "
            "mailbox must be the user's sign-in name (UPN) or object ID, which can differ from "
            "their email address.",
        ),
        ("", "Microsoft Graph returned HTTP 404: Resource not found"),
    ],
)
def test_graph_source_404_message_depends_on_act_as(act_as, message):
    def handler(request):
        return httpx.Response(
            404,
            json={"error": {"message": "Resource not found"}},
            request=request,
        )

    endpoint = Endpoint("graph", act_as=act_as)
    endpoint.token_provider = TokenProvider()
    source = GraphSource(endpoint, "contacts", transport=httpx.MockTransport(handler))

    with pytest.raises(PermanentError) as error:
        source.connect()

    assert str(error.value) == message


def test_graph_source_uses_act_as_for_calendar_and_series_master_detail():
    requests = []
    master = {
        "id": "series-1",
        "iCalUId": "series-uid",
        "subject": "Series",
        "type": "seriesMaster",
        "start": {"dateTime": "2024-07-01T16:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2024-07-01T17:00:00", "timeZone": "UTC"},
        "originalStartTimeZone": "UTC",
        "originalEndTimeZone": "UTC",
        "isAllDay": False,
        "recurrence": {
            "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
            "range": {"type": "numbered", "numberOfOccurrences": 5},
        },
        "changeKey": "series-change",
        "lastModifiedDateTime": "2024-06-01T12:00:00Z",
    }

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/calendars"):
            return _response(request, {"value": [{"id": "calendar-1", "name": "Main"}]})
        if path.endswith("/calendars/calendar-1/events"):
            return _response(request, {"value": [master]})
        if path.endswith("/events/series-1"):
            return _response(request, master)
        return _response(request, {})

    endpoint = Endpoint("graph", act_as="alice@example.com")
    endpoint.token_provider = TokenProvider()
    source = GraphSource(endpoint, "calendars", transport=httpx.MockTransport(handler)).connect()
    try:
        [scope] = source.scopes()
        assert scope.collection["href"] == "/users/alice@example.com/calendars/calendar-1/events"
        assert len(list(source.items(scope))) == 1
        assert [request.url.path for request in requests] == [
            "/v1.0/users/alice@example.com/calendars",
            "/v1.0/users/alice@example.com/calendars",
            "/v1.0/users/alice@example.com/calendars/calendar-1/events",
            "/v1.0/users/alice@example.com/events/series-1",
        ]
    finally:
        source.close()


def test_microsoft_app_account_saves_secret_and_shows_setup_without_rendering_it(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    client = TestClient(create_app(settings, store))
    with client:
        response = client.post(
            "/accounts",
            data={
                "name": "Production app",
                "type": "microsoft_app",
                "tenant": TENANT,
                "app_client_id": CLIENT_ID,
                "app_client_secret": CLIENT_SECRET,
                "admin_mode": "stalwart",
                "auth_method": "password",
                "url": "https://ignored.example.test",
                "host": "ignored.example.test",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        account_id = int(response.headers["location"].rsplit("/", 1)[-1])
        saved = store.get_account(account_id)
        assert saved["config"]["type"] == "microsoft_app"
        assert saved["config"]["tenant"] == TENANT
        assert saved["config"]["app_client_id"] == CLIENT_ID
        assert saved["config"]["auth_method"] == "client_credentials"
        assert saved["config"]["admin_mode"] == "microsoft"
        assert saved["config"]["app_credential"] == "secret"
        assert saved["config"]["client_id"] == ""
        assert saved["config"]["host"] == saved["config"]["url"] == ""
        assert saved["config"]["issuer_url"] == saved["config"]["scopes"] == ""
        assert secretbox.decrypt(saved["secrets_enc"]) == {"app_client_secret": CLIENT_SECRET}

        edit_page = client.get(f"/accounts/{account_id}")
        assert edit_page.status_code == 200
        assert "Secret saved; leave blank to keep it" in edit_page.text
        assert 'name="app_credential"' in edit_page.text
        assert "Certificate" in edit_page.text
        assert CLIENT_SECRET not in edit_page.text
        assert TENANT in edit_page.text
        assert CLIENT_ID in edit_page.text
        assert f"Connect-ExchangeOnline -Organization {TENANT}" in edit_page.text
        assert f"New-ServicePrincipal -AppId {CLIENT_ID}" in edit_page.text
        assert "<Enterprise application object ID>" in html.unescape(edit_page.text)
        assert "Exchange RBAC for Applications" in edit_page.text
        assert "Contacts.ReadWrite" in edit_page.text
        assert "Calendars.ReadWrite" in edit_page.text
        assert "MailboxSettings.ReadWrite" in edit_page.text
        assert "Mail.ReadWrite" in edit_page.text
        assert "Application Contacts.ReadWrite" in edit_page.text
        assert "Application Calendars.ReadWrite" in edit_page.text
        assert 'data-admin-mode="microsoft"' in client.get("/jobs/new").text

        accounts_page = client.get("/accounts")
        assert "App secret saved" in accounts_page.text
        assert f"{TENANT} · app-only" in accounts_page.text


@pytest.mark.parametrize(
    ("tenant", "secret", "expected"),
    [
        ("common", CLIENT_SECRET, "app-only access can't use common"),
        ("organizations", CLIENT_SECRET, "app-only access can't use common"),
        ("consumers", CLIENT_SECRET, "app-only access can't use common"),
        ("", CLIENT_SECRET, "app-only access can't use common"),
        ("not/a/tenant", CLIENT_SECRET, "app-only access can't use common"),
        (TENANT, "", "Enter the Microsoft app's client secret"),
    ],
)
def test_microsoft_app_account_rejects_invalid_tenant_or_missing_secret(tmp_path, tenant, secret, expected):
    settings, store, _secretbox = _system(tmp_path)
    with TestClient(create_app(settings, store)) as client:
        response = client.post(
            "/accounts",
            data={
                "name": "Invalid app",
                "type": "microsoft_app",
                "tenant": tenant,
                "app_client_id": CLIENT_ID,
                "app_client_secret": secret,
            },
        )

    assert response.status_code == 422
    assert expected in html.unescape(response.text)


@pytest.mark.parametrize("changed_field", ("tenant", "app_client_id"))
def test_changing_microsoft_app_identity_requires_a_new_secret(tmp_path, changed_field):
    settings, store, secretbox = _system(tmp_path)
    client = TestClient(create_app(settings, store))
    with client:
        created = client.post(
            "/accounts",
            data={
                "name": "Production app",
                "type": "microsoft_app",
                "tenant": TENANT,
                "app_client_id": CLIENT_ID,
                "app_client_secret": CLIENT_SECRET,
            },
            follow_redirects=False,
        )
        account_id = int(created.headers["location"].rsplit("/", 1)[-1])
        updated = {
            "name": "Production app",
            "type": "microsoft_app",
            "tenant": TENANT,
            "app_client_id": CLIENT_ID,
            "app_client_secret": "",
        }
        updated[changed_field] = "new-tenant.example" if changed_field == "tenant" else "new-app-id"
        response = client.post(
            f"/accounts/{account_id}",
            data=updated,
            follow_redirects=False,
        )

    assert response.status_code == 303
    assert "new+client+secret" in response.headers["location"]
    saved = store.get_account(account_id)
    assert saved["config"]["tenant"] == TENANT
    assert saved["config"]["app_client_id"] == CLIENT_ID
    assert secretbox.decrypt(saved["secrets_enc"]) == {"app_client_secret": CLIENT_SECRET}


def test_microsoft_app_blank_edit_keeps_secret_and_switching_type_drops_it(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    client = TestClient(create_app(settings, store))
    with client:
        created = client.post(
            "/accounts",
            data={
                "name": "Production app",
                "type": "microsoft_app",
                "tenant": TENANT,
                "app_client_id": CLIENT_ID,
                "app_client_secret": CLIENT_SECRET,
            },
            follow_redirects=False,
        )
        account_id = int(created.headers["location"].rsplit("/", 1)[-1])
        unchanged = client.post(
            f"/accounts/{account_id}",
            data={
                "name": "Production app",
                "type": "microsoft_app",
                "tenant": TENANT,
                "app_client_id": CLIENT_ID,
                "app_client_secret": "",
            },
            follow_redirects=False,
        )
        assert unchanged.status_code == 303
        assert secretbox.decrypt(store.get_account(account_id)["secrets_enc"]) == {
            "app_client_secret": CLIENT_SECRET
        }

        switched = client.post(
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

    assert switched.status_code == 303
    assert secretbox.decrypt(store.get_account(account_id)["secrets_enc"]) == {}


def test_microsoft_certificate_upload_download_and_private_key_storage(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    certificate, certificate_pem, key_pem = _certificate_pair()
    client = TestClient(create_app(settings, store))
    with client:
        created = client.post(
            "/accounts",
            data=_microsoft_app_form(
                app_credential="certificate",
                app_certificate_action="upload",
                app_certificate_pem=certificate_pem,
                app_certificate_key_pem=key_pem,
            ),
            follow_redirects=False,
        )
        assert created.status_code == 303
        account_id = int(created.headers["location"].rsplit("/", 1)[-1])
        saved = store.get_account(account_id)
        config = saved["config"]
        assert config["app_credential"] == "certificate"
        assert config["app_certificate_pem"] == certificate_pem
        assert config["app_certificate_thumbprint"] == certificate.fingerprint(hashes.SHA1()).hex().upper()
        assert "app_certificate_key" not in config
        assert key_pem not in saved["secrets_enc"]
        assert secretbox.decrypt(saved["secrets_enc"]) == {"app_certificate_key": key_pem}

        detail = client.get(f"/accounts/{account_id}")
        assert certificate.fingerprint(hashes.SHA1()).hex().upper() in detail.text
        assert config["app_certificate_expires"] in detail.text
        assert "Download certificate (.cer)" in detail.text
        assert key_pem not in detail.text
        certificate_download = client.get(f"/accounts/{account_id}/certificate.cer")
        assert certificate_download.status_code == 200
        assert certificate_download.headers["content-type"] == "application/x-pem-file"
        assert "attachment;" in certificate_download.headers["content-disposition"]
        assert certificate_download.content == certificate_pem.encode()
        assert b"PRIVATE KEY" not in certificate_download.content

        secret_account_id = _create_app_account(store, secretbox)
        assert client.get(f"/accounts/{secret_account_id}/certificate.cer").status_code == 404


def test_microsoft_certificate_generate_uses_selected_validity_and_encrypts_private_key(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    client = TestClient(create_app(settings, store))
    with client:
        form_page = client.get("/accounts/new")
        assert 'name="app_credential"' in form_page.text
        assert 'name="app_certificate_years"' in form_page.text
        assert '<option value="1" selected>1 year</option>' in form_page.text
        assert '<option value="2">2 years</option>' in form_page.text
        created = client.post(
            "/accounts",
            data=_microsoft_app_form(
                name="Generated app",
                app_credential="certificate",
                app_certificate_action="generate",
                app_certificate_years="2",
            ),
            follow_redirects=False,
        )
        assert created.status_code == 303
        account_id = int(created.headers["location"].rsplit("/", 1)[-1])
        saved = store.get_account(account_id)
        certificate = x509.load_pem_x509_certificate(saved["config"]["app_certificate_pem"].encode())
        private_key_pem = secretbox.decrypt(saved["secrets_enc"])["app_certificate_key"]
        private_key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
        common_name = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value

        assert private_key.key_size == 2048
        assert certificate.public_key().public_numbers() == private_key.public_key().public_numbers()
        assert common_name == "email-sync Generated app"
        assert certificate.issuer == certificate.subject
        assert certificate.signature_hash_algorithm.name == "sha256"
        assert (
            timedelta(days=729)
            < (certificate.not_valid_after_utc - certificate.not_valid_before_utc)
            < timedelta(days=731)
        )
        assert (
            saved["config"]["app_certificate_thumbprint"]
            == certificate.fingerprint(hashes.SHA1()).hex().upper()
        )
        assert "app_certificate_key" not in saved["config"]


def test_microsoft_certificate_generation_truncates_long_unicode_common_name(tmp_path):
    settings, store, _secretbox = _system(tmp_path)
    account_name = "é" * 100
    with TestClient(create_app(settings, store)) as client:
        response = client.post(
            "/accounts",
            data=_microsoft_app_form(
                name=account_name,
                app_credential="certificate",
                app_certificate_action="generate",
            ),
            follow_redirects=False,
        )

    assert response.status_code == 303
    account_id = int(response.headers["location"].rsplit("/", 1)[-1])
    certificate = x509.load_pem_x509_certificate(
        store.get_account(account_id)["config"]["app_certificate_pem"].encode()
    )
    common_name = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert len(common_name.encode("utf-8")) <= 64
    assert common_name.startswith("email-sync ")


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("mismatch", "does not match the private key"),
        ("ec", "must be RSA with at least 2048 bits"),
        ("small", "must be RSA with at least 2048 bits"),
        ("expired", "certificate has expired"),
    ],
)
def test_microsoft_certificate_upload_rejects_invalid_credentials(tmp_path, case, message):
    settings, store, _secretbox = _system(tmp_path)
    _certificate, certificate_pem, key_pem = _certificate_pair()
    if case == "mismatch":
        _other_certificate, _other_pem, key_pem = _certificate_pair()
    elif case == "ec":
        ec_key = ec.generate_private_key(ec.SECP256R1())
        key_pem = ec_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
    elif case == "small":
        _small_certificate, certificate_pem, key_pem = _certificate_pair(key_size=1024)
    elif case == "expired":
        _expired_certificate, certificate_pem, key_pem = _certificate_pair(valid_days=-1)

    with TestClient(create_app(settings, store)) as client:
        response = client.post(
            "/accounts",
            data=_microsoft_app_form(
                app_credential="certificate",
                app_certificate_action="upload",
                app_certificate_pem=certificate_pem,
                app_certificate_key_pem=key_pem,
            ),
        )

    assert response.status_code == 422
    assert message in html.unescape(response.text)
    assert "PRIVATE KEY" not in response.text


def test_microsoft_certificate_edit_keeps_credentials_and_switch_to_secret_drops_them(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    client = TestClient(create_app(settings, store))
    with client:
        created = client.post(
            "/accounts",
            data=_microsoft_app_form(
                app_credential="certificate",
                app_certificate_action="generate",
                app_certificate_years="1",
            ),
            follow_redirects=False,
        )
        account_id = int(created.headers["location"].rsplit("/", 1)[-1])
        before = store.get_account(account_id)
        before_key = secretbox.decrypt(before["secrets_enc"])["app_certificate_key"]
        before_config = before["config"]

        unchanged = client.post(
            f"/accounts/{account_id}",
            data=_microsoft_app_form(app_credential="certificate"),
            follow_redirects=False,
        )
        assert unchanged.status_code == 303
        kept = store.get_account(account_id)
        assert secretbox.decrypt(kept["secrets_enc"]) == {"app_certificate_key": before_key}
        assert kept["config"]["app_certificate_pem"] == before_config["app_certificate_pem"]
        assert kept["config"]["app_certificate_thumbprint"] == before_config["app_certificate_thumbprint"]
        assert kept["config"]["app_certificate_expires"] == before_config["app_certificate_expires"]

        switched = client.post(
            f"/accounts/{account_id}",
            data=_microsoft_app_form(app_credential="secret", app_client_secret="replacement-secret"),
            follow_redirects=False,
        )
        assert switched.status_code == 303
        saved = store.get_account(account_id)
        assert saved["config"]["app_credential"] == "secret"
        assert "app_certificate_pem" not in saved["config"]
        assert "app_certificate_thumbprint" not in saved["config"]
        assert "app_certificate_expires" not in saved["config"]
        assert secretbox.decrypt(saved["secrets_enc"]) == {"app_client_secret": "replacement-secret"}

        switched_back = client.post(
            f"/accounts/{account_id}",
            data=_microsoft_app_form(
                app_credential="certificate",
                app_certificate_action="generate",
                app_certificate_years="1",
            ),
            follow_redirects=False,
        )
        assert switched_back.status_code == 303
        saved = store.get_account(account_id)
        assert saved["config"]["app_credential"] == "certificate"
        assert "app_client_secret" not in saved["config"]
        switched_back_secrets = secretbox.decrypt(saved["secrets_enc"])
        assert set(switched_back_secrets) == {"app_certificate_key"}
        assert switched_back_secrets["app_certificate_key"]


def test_microsoft_certificate_expiry_badges_cover_valid_warning_and_expired_states(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    now = datetime.now(UTC)
    expirations = {}
    for name, delta in (("Valid cert", 60), ("Soon cert", 29), ("Expired cert", -1)):
        expires = (now + timedelta(days=delta)).replace(microsecond=0)
        expirations[name] = expires.date().isoformat()
        store.create_account(
            name,
            {
                "type": "microsoft_app",
                "tenant": TENANT,
                "app_client_id": CLIENT_ID,
                "app_credential": "certificate",
                "app_certificate_expires": expires.isoformat().replace("+00:00", "Z"),
            },
            secretbox.encrypt({"app_certificate_key": "encrypted-only"}),
        )

    with TestClient(create_app(settings, store)) as client:
        accounts = client.get("/accounts").text

    assert f'badge badge-completed">Certificate expires {expirations["Valid cert"]}' in accounts
    assert f'badge badge-paused">Certificate expires {expirations["Soon cert"]}' in accounts
    assert f'badge badge-failed">Certificate expires {expirations["Expired cert"]}' in accounts


def test_bulk_preview_accepts_microsoft_app_source_and_sets_act_as(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    app_id = _create_app_account(store, secretbox)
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
        "name": "App migration",
        "users": "source@example.test -> destination@example.test",
        "mail_source_type": "imap",
        "mail_source_account_id": str(app_id),
        "mail_dest_type": "imap",
        "mail_dest_account_id": str(stalwart_id),
        "workers": "1",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)
        assert preview.status_code == 200
        assert "App migration: source@example.test → destination@example.test" in preview.text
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
    assert job["config"]["options"]["dry_run"] is True


def test_bulk_preview_accepts_microsoft_app_graph_contacts_both_sides(tmp_path):
    settings, store, secretbox = _system(tmp_path)
    app_id = _create_app_account(store, secretbox)
    manager = JobManager(store, secretbox, settings)
    manager._scheduler_loop = lambda: None
    form = {
        "name": "App contacts",
        "users": "source@example.test -> destination@example.test",
        "contacts_source_type": "graph",
        "contacts_source_account_id": str(app_id),
        "contacts_dest_type": "graph",
        "contacts_dest_account_id": str(app_id),
        "workers": "1",
    }

    with TestClient(create_app(settings, store, manager)) as client:
        preview = client.post("/jobs/bulk", data=form)

    assert preview.status_code == 200
    assert "App contacts: source@example.test → destination@example.test" in preview.text
    assert store.list_jobs() == []
