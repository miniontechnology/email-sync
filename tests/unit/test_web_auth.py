import stat

import pytest
from fastapi.testclient import TestClient

from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.jobs.manager import JobManager
from emailsync.web.app import create_app
from emailsync.web.auth import CSRF_HEADER, SESSION_COOKIE, safe_next

pytestmark = pytest.mark.anonymous_client

PASSWORD = "correct horse battery staple"


def _app(tmp_path, password=PASSWORD):
    settings = Settings(tmp_path, "test-key", 2, False, "INFO", admin_password=password)
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    return create_app(settings, store, JobManager(store, secretbox, settings)), store


def _sign_in(client, password=PASSWORD):
    return client.post("/login", data={"password": password, "next": "/accounts"}, follow_redirects=False)


def _csrf(client):
    return client.app.state.auth.csrf_token(client.cookies[SESSION_COOKIE])


SENSITIVE_POSTS = [
    ("/jobs", {"name": "x"}),
    ("/jobs/1/run-real", {}),
    ("/jobs/1/deletions/apply", {}),
    ("/accounts", {"name": "x", "type": "imap"}),
    ("/accounts/1/delete", {}),
    ("/oauth/complete", {"state": "x", "code": "y"}),
    ("/settings/notifications", {"action": "save"}),
]


def test_unauthenticated_requests_are_rejected(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        page = client.get("/accounts", headers={"accept": "text/html"})
        assert page.status_code == 303
        assert page.headers["location"] == "/login?next=%2Faccounts"
        assert client.get("/jobs/1/deleted/contacts").status_code == 401
        assert client.get("/api/jobs").status_code == 401
        for path, data in SENSITIVE_POSTS:
            assert client.post(path, data=data).status_code == 401, path
        assert client.post("/api/test", json={"type": "imap", "host": "127.0.0.1"}).status_code == 401
        assert client.post("/api/folders", json={}).status_code == 401
        assert client.post("/api/collections", json={}).status_code == 401
        client.cookies.set(SESSION_COOKIE, "1.2.3")
        assert client.post("/accounts", data={"name": "x"}).status_code == 401
    assert store.list_accounts() == []


def test_login_rejects_wrong_password_and_sets_session(tmp_path):
    app, _store = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        wrong = _sign_in(client, "nope")
        assert wrong.status_code == 401
        assert SESSION_COOKIE not in client.cookies
        response = _sign_in(client)
        assert response.status_code == 303
        assert response.headers["location"] == "/accounts"
        assert "httponly" in response.headers["set-cookie"].lower()
        assert "samesite=lax" in response.headers["set-cookie"].lower()
        page = client.get("/accounts")
        assert page.status_code == 200
        assert f'name="csrf_token" value="{_csrf(client)}"' in page.text
        client.post("/logout", data={"csrf_token": _csrf(client)})
        assert client.get("/api/jobs").status_code == 401


def test_login_is_rate_limited(tmp_path):
    app, _store = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        for _ in range(10):
            assert _sign_in(client, "nope").status_code == 401
        assert _sign_in(client).status_code == 429


def test_signed_in_posts_require_csrf_token(tmp_path):
    app, store = _app(tmp_path)
    form = {"name": "Mail", "type": "imap", "host": "imap.example.test", "username": "alice"}
    with TestClient(app, follow_redirects=False) as client:
        _sign_in(client)
        assert client.post("/accounts", data=form).status_code == 403
        assert client.post("/accounts", data={**form, "csrf_token": "wrong"}).status_code == 403
        assert client.post("/settings/notifications", data={"action": "save"}).status_code == 403
        assert client.post("/jobs/1/deletions/apply").status_code == 403
        assert store.list_accounts() == []
        assert client.post("/accounts", data={**form, "csrf_token": _csrf(client)}).status_code == 303
        assert len(store.list_accounts()) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example"},
        {"origin": "null"},
        {"referer": "https://evil.example/page"},
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
    ],
)
def test_cross_site_posts_are_rejected_even_with_session(tmp_path, headers):
    app, store = _app(tmp_path)
    form = {"name": "Mail", "type": "imap", "host": "imap.example.test", "username": "alice"}
    with TestClient(app, follow_redirects=False) as client:
        _sign_in(client)
        response = client.post("/accounts", data={**form, "csrf_token": _csrf(client)}, headers=headers)
        assert response.status_code == 403
        assert client.post("/login", data={"password": PASSWORD}, headers=headers).status_code == 403
    assert store.list_accounts() == []


def test_same_origin_post_is_accepted(tmp_path):
    app, store = _app(tmp_path)
    form = {"name": "Mail", "type": "imap", "host": "imap.example.test", "username": "alice"}
    with TestClient(app, follow_redirects=False) as client:
        _sign_in(client)
        headers = {"origin": "http://testserver", "sec-fetch-site": "same-origin"}
        response = client.post("/accounts", data={**form, "csrf_token": _csrf(client)}, headers=headers)
    assert response.status_code == 303
    assert len(store.list_accounts()) == 1


@pytest.mark.parametrize("path", ["/api/test", "/api/folders", "/api/collections"])
def test_json_api_rejects_text_plain_and_missing_csrf(tmp_path, path):
    app, _store = _app(tmp_path)
    body = '{"type": "imap", "host": "127.0.0.1"}'
    with TestClient(app, follow_redirects=False) as client:
        _sign_in(client)
        token = _csrf(client)
        text_plain = client.post(
            path, content=body, headers={"content-type": "text/plain", CSRF_HEADER: token}
        )
        assert text_plain.status_code == 415
        no_token = client.post(path, content=body, headers={"content-type": "application/json"})
        assert no_token.status_code == 403
        accepted = client.post(
            path, content=body, headers={"content-type": "application/json", CSRF_HEADER: token}
        )
        assert accepted.status_code not in (401, 403, 415)


def test_multipart_upload_api_uses_csrf_header(tmp_path):
    app, _store = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        _sign_in(client)
        files = {"files": ("mail.mbox", b"sample", "application/mbox")}
        no_token = client.post(
            "/api/uploads",
            data={"kind": "invalid", "side": "source"},
            files=files,
        )
        accepted = client.post(
            "/api/uploads",
            data={"kind": "invalid", "side": "source"},
            files=files,
            headers={CSRF_HEADER: _csrf(client)},
        )

    assert no_token.status_code == 403
    assert accepted.status_code == 400


def test_generated_password_is_saved_privately(tmp_path):
    app, _store = _app(tmp_path, password=None)
    password_file = tmp_path / "admin-password"
    password = password_file.read_text().strip()
    assert len(password) >= 20
    assert stat.S_IMODE(password_file.stat().st_mode) == 0o600
    with TestClient(app, follow_redirects=False) as client:
        assert _sign_in(client, password).status_code == 303
    again, _store = _app(tmp_path, password=None)
    assert again.state.auth.check_password(password)


def test_changing_password_invalidates_sessions(tmp_path):
    app, _store = _app(tmp_path)
    with TestClient(app, follow_redirects=False) as client:
        _sign_in(client)
        session = client.cookies[SESSION_COOKIE]
    changed, _store = _app(tmp_path, password="a different password")
    assert not changed.state.auth.valid_session(session)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/jobs/1", "/jobs/1"),
        ("//evil.example", "/"),
        ("https://evil.example", "/"),
        ("/\\evil.example", "/"),
        ("jobs", "/"),
        (None, "/"),
    ],
)
def test_login_redirect_stays_on_site(value, expected):
    assert safe_next(value) == expected
