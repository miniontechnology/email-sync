import pytest
from fastapi.testclient import TestClient

from emailsync.web.auth import CSRF_HEADER, SESSION_COOKIE


@pytest.fixture(autouse=True)
def signed_in_test_clients(request, monkeypatch):
    """Sign every web TestClient in, so tests exercise the app behind its login and CSRF checks."""
    if request.node.get_closest_marker("anonymous_client"):
        return
    original_enter = TestClient.__enter__

    def enter(self):
        client = original_enter(self)
        auth = getattr(getattr(self.app, "state", None), "auth", None)
        if auth is not None:
            session = auth.issue_session()
            client.cookies.set(SESSION_COOKIE, session)
            client.headers[CSRF_HEADER] = auth.csrf_token(session)
        return client

    monkeypatch.setattr(TestClient, "__enter__", enter)
