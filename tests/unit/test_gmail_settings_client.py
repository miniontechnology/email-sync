import re

import httpx
import pytest

from emailsync.errors import AuthError, DailyLimitError, PermanentError, ThrottledError, TransientError
from emailsync.options import Endpoint
from emailsync.settings.gmail import GmailSettingsClient


class TokenProvider:
    def __init__(self):
        self.values = ["old-token", "new-token"]
        self.calls = []

    def token(self, force_refresh=False, rejected_token=None):
        self.calls.append((force_refresh, rejected_token))
        return self.values[1] if force_refresh else self.values[0]


def _endpoint(provider=None, token="test-token"):
    endpoint = Endpoint("gmail_api", url="https://gmail.googleapis.com", token=token)
    endpoint.token_provider = provider
    return endpoint


def test_gmail_settings_client_uses_settings_api_paths_and_payloads():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.raw_path, request.headers.get("Authorization")))
        if request.method == "GET" and request.url.path.endswith("/settings/filters"):
            return httpx.Response(200, json={"filter": [{"id": "f1"}]})
        if request.method == "POST" and request.url.path.endswith("/settings/filters"):
            assert request.read() == b'{"criteria":{"from":"a@example.test"},"action":{"star":true}}'
            return httpx.Response(
                200,
                json={
                    "id": "created",
                    "criteria": {"from": "a@example.test"},
                    "action": {"star": True},
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path.endswith("/labels"):
            return httpx.Response(
                200, json={"labels": [{"id": "Label_1", "name": "Project", "type": "user"}]}
            )
        if request.method == "POST" and request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"id": "Label_2"})
        if request.method == "GET" and request.url.path.endswith("/settings/vacation"):
            return httpx.Response(200, json={"enableAutoReply": True})
        if request.method == "PUT" and request.url.path.endswith("/settings/vacation"):
            assert request.read() == b'{"enableAutoReply":false}'
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path.endswith("/settings/sendAs"):
            return httpx.Response(200, json={"sendAs": [{"sendAsEmail": "a@example.test"}]})
        if request.method == "PATCH" and request.url.path.endswith("/settings/sendAs/a@example.test"):
            assert request.read() == b'{"signature":"<p>Hi</p>"}'
            return httpx.Response(
                200,
                json={"sendAsEmail": "a@example.test", "signature": "<p>Hi</p>"},
            )
        return httpx.Response(404, json={"error": {"message": "unexpected path"}})

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        assert client.connect() is client
        assert client.filters() == [{"id": "f1"}]
        assert client.create_filter({"from": "a@example.test"}, {"star": True}) == {
            "id": "created",
            "criteria": {"from": "a@example.test"},
            "action": {"star": True},
        }
        assert client.delete_filter("filter/1") is True
        assert client.labels() == [{"id": "Label_1", "name": "Project", "type": "user"}]
        assert client.create_label("New") == "Label_2"
        assert client.vacation() == {"enableAutoReply": True}
        assert client.set_vacation({"enableAutoReply": False}) is True
        assert client.send_as() == [{"sendAsEmail": "a@example.test"}]
        assert client.set_signature("a@example.test", "<p>Hi</p>") == {
            "sendAsEmail": "a@example.test",
            "signature": "<p>Hi</p>",
        }
    finally:
        client.close()

    assert all(authorization == "Bearer test-token" for _, _, authorization in seen)
    assert any(path.endswith(b"/settings/filters/filter%2F1") for _, path, _ in seen)


def test_gmail_settings_client_reconnects_after_close():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"filter": []})

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    client.close()
    try:
        assert client.connect() is client
        assert client.filters() == []
    finally:
        client.close()

    assert calls == ["/gmail/v1/users/me/settings/filters"]


def test_gmail_settings_client_refreshes_once_after_401():
    provider = TokenProvider()
    calls = []

    def handler(request):
        calls.append(request.headers["Authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return httpx.Response(200, json={"filter": []})

    client = GmailSettingsClient(_endpoint(provider), transport=httpx.MockTransport(handler))
    try:
        assert client.filters() == []
    finally:
        client.close()

    assert calls == ["Bearer old-token", "Bearer new-token"]
    assert provider.calls == [(False, None), (True, "old-token")]


@pytest.mark.parametrize(
    ("workspace", "reason", "expected"),
    [
        (
            False,
            "insufficientPermissions",
            "Sign in again on the account page to grant Gmail settings access (gmail.settings.basic).",
        ),
        (
            False,
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
            "Sign in again on the account page to grant Gmail settings access (gmail.settings.basic).",
        ),
        (
            True,
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
            "Add gmail.settings.basic and gmail.labels to the domain-wide delegation.",
        ),
    ],
)
def test_gmail_settings_scope_errors_are_actionable(workspace, reason, expected):
    def handler(_request):
        return httpx.Response(
            403,
            json={
                "error": {
                    "message": "insufficient permission",
                    "errors": [{"reason": reason}],
                }
            },
        )

    endpoint = _endpoint()
    endpoint.google_workspace = workspace
    client = GmailSettingsClient(endpoint, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(AuthError, match=re.escape(expected)):
            client.filters()
    finally:
        client.close()


def test_gmail_settings_client_reports_google_error_message():
    def handler(_request):
        return httpx.Response(400, json={"error": {"message": "Invalid filter criteria"}})

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PermanentError, match="Invalid filter criteria"):
            client.create_filter({}, {})
    finally:
        client.close()


@pytest.mark.parametrize(
    ("reason", "error_type"),
    [
        ("dailyLimitExceeded", DailyLimitError),
        ("quotaExceeded", DailyLimitError),
        ("rateLimitExceeded", ThrottledError),
        ("userRateLimitExceeded", ThrottledError),
    ],
)
def test_gmail_settings_client_classifies_google_403_limits(reason, error_type):
    def handler(_request):
        return httpx.Response(
            403,
            headers={"Retry-After": "3600"},
            json={"error": {"message": "quota reached", "errors": [{"reason": reason}]}},
        )

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(error_type) as caught:
            client.filters()
    finally:
        client.close()

    assert caught.value.retry_after == 3600


@pytest.mark.parametrize(("status", "retry_after"), [(429, 17), (503, 23)])
def test_gmail_settings_client_honors_retry_after(status, retry_after):
    def handler(_request):
        return httpx.Response(status, headers={"Retry-After": str(retry_after)}, text="slow down")

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ThrottledError) as error:
            client.filters()
    finally:
        client.close()
    assert error.value.retry_after == retry_after
    assert isinstance(error.value, TransientError)


def test_gmail_settings_client_429_without_retry_after_keeps_delay_unknown():
    def handler(_request):
        return httpx.Response(429, text="slow down")

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ThrottledError) as error:
            client.filters()
    finally:
        client.close()

    assert error.value.retry_after is None


@pytest.mark.parametrize("status", [500, 502, 503])
def test_gmail_settings_client_uses_transient_errors_for_server_failures(status):
    def handler(_request):
        return httpx.Response(status, text="temporary problem")

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TransientError, match=f"HTTP {status}"):
            client.filters()
    finally:
        client.close()


def test_gmail_settings_client_503_with_invalid_retry_after_is_transient():
    def handler(_request):
        return httpx.Response(503, headers={"Retry-After": "later"}, text="temporary problem")

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TransientError, match="HTTP 503"):
            client.filters()
    finally:
        client.close()


def test_gmail_settings_client_does_not_retry_post_after_unknown_transport_outcome():
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("connection dropped")

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PermanentError, match="POST outcome is unknown"):
            client.create_filter({}, {})
    finally:
        client.close()
    assert calls == 1


def test_gmail_settings_client_reuses_label_after_conflict():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(409, json={"error": {"message": "already exists"}})
        return httpx.Response(
            200,
            json={"labels": [{"id": "Label_Existing", "name": "Projects", "type": "user"}]},
        )

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        assert client.create_label("Projects") == "Label_Existing"
    finally:
        client.close()


def test_gmail_settings_client_wraps_get_transport_failures_as_transient():
    def handler(_request):
        raise httpx.ConnectError("connection refused")

    client = GmailSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TransientError):
            client.filters()
    finally:
        client.close()
