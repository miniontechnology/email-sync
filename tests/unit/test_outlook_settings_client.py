import json
from urllib.parse import parse_qs

import httpx
import pytest

from emailsync.errors import AuthError
from emailsync.options import Endpoint
from emailsync.settings.outlook import GraphSettingsClient


class TokenProvider:
    def token(self, **_kwargs):
        return "graph-token"


def _endpoint(*, act_as="", app_only=False):
    endpoint = Endpoint(
        "graph_settings",
        account_id=1,
        act_as=act_as,
        url="https://graph.microsoft.com/v1.0",
    )
    endpoint.token_provider = TokenProvider()
    endpoint.microsoft_app_only = app_only
    return endpoint


def _response(request, status=200, payload=None, headers=None):
    response_args = {"headers": headers, "request": request}
    if payload is not None:
        response_args["json"] = payload
    return httpx.Response(status, **response_args)


def _json_body(request):
    return json.loads(request.content)


def test_graph_settings_client_reads_and_writes_rules_and_automatic_replies():
    requests = []
    setting = {"status": "alwaysEnabled", "externalAudience": "all"}

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path.endswith("/messageRules"):
            if parse_qs(request.url.query.decode()).get("$skiptoken") == ["next"]:
                return _response(request, payload={"value": [{"id": "rule-2"}]})
            return _response(
                request,
                payload={
                    "value": [{"id": "rule-1"}],
                    "@odata.nextLink": (
                        "https://graph.microsoft.com/v1.0/users/bob@example.test/"
                        "mailFolders/inbox/messageRules?$skiptoken=next"
                    ),
                },
            )
        if request.method == "POST" and path.endswith("/messageRules"):
            return _response(request, payload={"id": "created", **_json_body(request)})
        if request.method == "PATCH" and path.endswith("/messageRules/rule-1"):
            return _response(request, payload={"id": "rule-1", **_json_body(request)})
        if request.method == "DELETE" and path.endswith("/messageRules/rule-1"):
            return _response(request, status=204)
        if request.method == "GET" and path.endswith("/automaticRepliesSetting"):
            return _response(request, payload=setting)
        if request.method == "PATCH" and path.endswith("/mailboxSettings"):
            return _response(request, payload={"automaticRepliesSetting": setting})
        return _response(request, status=404, payload={"error": {"message": path}})

    client = GraphSettingsClient(
        _endpoint(act_as="bob@example.test"),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert [rule["id"] for rule in client.rules()] == ["rule-1", "rule-2"]
        assert client.create_rule({"displayName": "New"})["id"] == "created"
        assert client.update_rule("rule-1", {"displayName": "Changed"})["displayName"] == "Changed"
        assert client.delete_rule("rule-1") is True
        assert client.automatic_replies() == setting
        assert client.set_automatic_replies(setting) == setting

        assert all(request.url.path.startswith("/v1.0/users/bob@example.test/") for request in requests)
        assert all(request.headers["Authorization"] == "Bearer graph-token" for request in requests)
        first_rules_request = next(
            request
            for request in requests
            if request.method == "GET" and request.url.path.endswith("/messageRules")
        )
        assert parse_qs(first_rules_request.url.query.decode())["$top"] == ["100"]
    finally:
        client.close()


def test_graph_settings_folders_walk_well_known_roles_and_ignore_missing_roles():
    def handler(request):
        path = request.url.path
        if path == "/v1.0/me/mailFolders" and "$skiptoken=folders" in request.url.query.decode():
            return _response(request, payload={"value": [{"id": "archive-id", "displayName": "Archive"}]})
        if path == "/v1.0/me/mailFolders":
            return _response(
                request,
                payload={
                    "value": [
                        {"id": "inbox-id", "displayName": "Inbox"},
                        {"id": "projects-id", "displayName": "Projects"},
                    ],
                    "@odata.nextLink": ("https://graph.microsoft.com/v1.0/me/mailFolders?$skiptoken=folders"),
                },
            )
        if path.endswith("/inbox-id/childFolders"):
            return _response(request, payload={"value": [{"id": "receipts-id", "displayName": "Receipts"}]})
        if path.endswith("/projects-id/childFolders"):
            return _response(request, payload={"value": [{"id": "sub-id", "displayName": "Sub"}]})
        if path.endswith("/archive-id/childFolders") or path.endswith("/receipts-id/childFolders"):
            return _response(request, payload={"value": []})
        if path.endswith("/mailFolders/inbox"):
            return _response(request, payload={"id": "inbox-id", "displayName": "Inbox"})
        if path.endswith("/mailFolders/archive"):
            return _response(request, payload={"id": "archive-id", "displayName": "Archive"})
        if path.endswith("/mailFolders/deleteditems"):
            return _response(request, status=404, payload={"error": {"message": "missing"}})
        if path.endswith("/mailFolders/junkemail"):
            return _response(request, payload={"id": "junk-id", "displayName": "Junk Email"})
        return _response(request, payload={"value": []})

    client = GraphSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        ids_to_paths, paths_to_ids = client.folders()

        assert ids_to_paths == {
            "inbox-id": "@inbox",
            "projects-id": "Projects",
            "sub-id": "Projects/Sub",
            "archive-id": "@archive",
            "junk-id": "@junk",
            "receipts-id": "INBOX/Receipts",
        }
        assert paths_to_ids["projects/sub"] == "sub-id"
        assert paths_to_ids["inbox/receipts"] == "receipts-id"
        assert "@trash" not in paths_to_ids
    finally:
        client.close()


def test_graph_settings_ensure_folder_creates_nested_root_and_inbox_segments():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/mailFolders":
            return _response(
                request,
                payload={"value": [{"id": "inbox-id", "displayName": "Inbox"}]},
            )
        if request.method == "GET" and path.endswith("/inbox-id/childFolders"):
            return _response(request, payload={"value": []})
        if request.method == "GET" and path.endswith("/mailFolders/inbox"):
            return _response(request, payload={"id": "inbox-id", "displayName": "Inbox"})
        if request.method == "GET" and any(
            path.endswith(f"/mailFolders/{name}") for name in ("archive", "deleteditems", "junkemail")
        ):
            return _response(request, status=404, payload={"error": {"message": "missing"}})
        if request.method == "POST":
            name = _json_body(request)["displayName"]
            return _response(request, payload={"id": f"id-{name.casefold()}", "displayName": name})
        return _response(request, payload={"value": []})

    client = GraphSettingsClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        assert client.ensure_folder("Parent/Child/Leaf") == "id-leaf"
        assert client.ensure_folder("INBOX/Inbox Child/Nested") == "id-nested"

        created = [request for request in requests if request.method == "POST"]
        assert [(request.url.path, _json_body(request)["displayName"]) for request in created] == [
            ("/v1.0/me/mailFolders", "Parent"),
            ("/v1.0/me/mailFolders/id-parent/childFolders", "Child"),
            ("/v1.0/me/mailFolders/id-child/childFolders", "Leaf"),
            ("/v1.0/me/mailFolders/inbox-id/childFolders", "Inbox Child"),
            ("/v1.0/me/mailFolders/id-inbox child/childFolders", "Nested"),
        ]
    finally:
        client.close()


@pytest.mark.parametrize(
    ("app_only", "message"),
    [
        (
            False,
            "Sign in again on the account page to grant mailbox settings access "
            "(MailboxSettings.ReadWrite and Mail.ReadWrite).",
        ),
        (
            True,
            "Add the MailboxSettings.ReadWrite and Mail.ReadWrite application permissions "
            "and grant admin consent.",
        ),
    ],
)
def test_graph_settings_connection_maps_403_to_permission_guidance(app_only, message):
    client = GraphSettingsClient(
        _endpoint(app_only=app_only),
        transport=httpx.MockTransport(
            lambda request: _response(
                request,
                status=403,
                payload={"error": {"message": "insufficient permission"}},
            )
        ),
    )
    try:
        with pytest.raises(AuthError) as exc_info:
            client.connect()
        assert str(exc_info.value) == message
    finally:
        client.close()
