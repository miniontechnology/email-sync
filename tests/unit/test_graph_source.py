import json
from urllib.parse import parse_qs

import httpx
import pytest

from emailsync import db
from emailsync.connectors.graph import GraphClient
from emailsync.dav.graph_convert import (
    GRAPH_ATTACHMENT_PREFIX,
    add_vcard_photo,
    event_to_ics,
    graph_attachment_placeholders,
    ics_to_graph_event,
)
from emailsync.dav.graph_source import EVENT_FIELDS, GraphSource
from emailsync.dav.pipeline import _make_source
from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError
from emailsync.jobs.control import RunControl
from emailsync.options import Endpoint, JobConfig, Options


class TokenProvider:
    def __init__(self, token="graph-token"):
        self.value = token
        self.calls = 0

    def token(self, **_kwargs):
        self.calls += 1
        return self.value


def _endpoint():
    endpoint = Endpoint("graph", account_id=1)
    endpoint.token_provider = TokenProvider()
    return endpoint


def _response(request, value, status=200, headers=None):
    return httpx.Response(status, json=value, headers=headers, request=request)


def test_graph_contact_scopes_sort_deduplicate_and_page_items():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        query = parse_qs(request.url.query.decode())
        if path == "/v1.0/me/contactFolders":
            if query.get("$skiptoken") == ["folders-page-2"]:
                return _response(
                    request,
                    {
                        "value": [{"id": "z-folder", "displayName": "zeta"}],
                    },
                )
            return _response(
                request,
                {
                    "value": [
                        {"id": "c-folder", "displayName": "Contacts"},
                        {"id": "c-folder-2", "displayName": "contacts"},
                        {"id": "a-folder", "displayName": "Alpha"},
                    ],
                    "@odata.nextLink": (
                        "https://graph.microsoft.com/v1.0/me/contactFolders?$skiptoken=folders-page-2"
                    ),
                },
            )
        if path.endswith("/childFolders"):
            return _response(request, {"value": []})
        if path == "/v1.0/me/contacts":
            if query.get("$skiptoken") == ["contacts-page-2"]:
                return _response(
                    request,
                    {
                        "value": [
                            {
                                "id": "person-2",
                                "changeKey": "v2",
                                "displayName": "Second",
                            }
                        ]
                    },
                )
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": "person-1",
                            "changeKey": "v1",
                            "displayName": "First",
                        }
                    ],
                    "@odata.nextLink": (
                        "https://graph.microsoft.com/v1.0/me/contacts?$skiptoken=contacts-page-2"
                    ),
                },
            )
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        assert [scope.name for scope in scopes] == [
            "Contacts",
            "Alpha",
            "Contacts (2)",
            "contacts (3)",
            "zeta",
        ]
        assert scopes[0].collection["href"] == "/me/contacts"
        assert scopes[2].collection["href"] == "/me/contactFolders/c-folder/contacts"
        assert scopes[3].collection["href"] == "/me/contactFolders/c-folder-2/contacts"
        connection_checks = [
            request
            for request in requests
            if request.url.path == "/v1.0/me/contactFolders"
            and parse_qs(request.url.query.decode()).get("$top") == ["1"]
        ]
        assert len(connection_checks) == 1
        assert parse_qs(connection_checks[0].url.query.decode()) == {
            "$top": ["1"],
            "$select": ["id"],
        }

        items = list(source.items(scopes[0]))
        assert [item.uid for item in items] == ["person-1", "person-2"]
        assert [(item.ref, item.etag) for item in items] == [("person-1", "v1"), ("person-2", "v2")]

        follow_up = next(
            request
            for request in requests
            if request.url.path == "/v1.0/me/contacts" and "$skiptoken" in request.url.query.decode()
        )
        assert "$top" not in follow_up.url.query.decode()
        first_contacts_page = next(
            request
            for request in requests
            if request.url.path == "/v1.0/me/contacts" and "$skiptoken" not in request.url.query.decode()
        )
        assert parse_qs(first_contacts_page.url.query.decode())["$top"] == ["100"]
        assert all(request.headers["Authorization"] == "Bearer graph-token" for request in requests)
    finally:
        source.close()


def test_graph_source_emits_contact_photo_as_folded_vcard():
    contact = {"id": "person", "changeKey": "v1", "displayName": "Person"}
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/photo/$value"):
            return httpx.Response(
                200,
                content=b"photo bytes",
                headers={"Content-Type": "image/png"},
                request=request,
            )
        if request.url.path == "/v1.0/me/contacts":
            return _response(request, {"value": [contact]})
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        item = list(source.items(source.scopes()[0]))[0]
        assert b"PHOTO;ENCODING=b;TYPE=PNG:cGhvdG8gYnl0ZXM=" in item.data
        assert sum(request.url.path.endswith("/photo/$value") for request in requests) == 1
    finally:
        source.close()


@pytest.mark.parametrize("content_type", [";", ""])
def test_add_vcard_photo_defaults_blank_media_type_to_jpeg(content_type):
    vcard = "BEGIN:VCARD\r\nVERSION:3.0\r\nEND:VCARD\r\n"

    result = add_vcard_photo(vcard, b"photo bytes", content_type)

    assert "PHOTO;ENCODING=b;TYPE=JPEG:cGhvdG8gYnl0ZXM=" in result


def test_graph_source_skips_missing_contact_photos_and_honors_option():
    contact = {"id": "person", "changeKey": "v1", "displayName": "Person"}
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/photo/$value"):
            return _response(request, {"error": {"message": "No photo"}}, status=404)
        if request.url.path == "/v1.0/me/contacts":
            return _response(request, {"value": [contact]})
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        item = list(source.items(source.scopes()[0]))[0]
        assert b"PHOTO" not in item.data
    finally:
        source.close()

    requests.clear()
    source = GraphSource(
        _endpoint(),
        "contacts",
        transport=httpx.MockTransport(handler),
        graph_contact_photos=False,
    ).connect()
    try:
        item = list(source.items(source.scopes()[0]))[0]
        assert b"PHOTO" not in item.data
        assert not any(request.url.path.endswith("/photo/$value") for request in requests)
    finally:
        source.close()


def test_graph_contact_scopes_walk_nested_folders_depth_first_and_page_children():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        query = parse_qs(request.url.query.decode())
        if path == "/v1.0/me/contactFolders":
            folders = [
                {"id": "work", "displayName": "Work"},
                {"id": "zeta", "displayName": "Zeta"},
            ]
            return _response(request, {"value": folders[:1] if query.get("$top") == ["1"] else folders[::-1]})
        if path == "/v1.0/me/contactFolders/work/childFolders":
            if query.get("$skiptoken") == ["children-page-2"]:
                return _response(request, {"value": [{"id": "clients", "displayName": "Clients"}]})
            return _response(
                request,
                {
                    "value": [{"id": "projects", "displayName": "Projects"}],
                    "@odata.nextLink": (
                        "https://graph.microsoft.com/v1.0/me/contactFolders/work/childFolders"
                        "?$skiptoken=children-page-2"
                    ),
                },
            )
        if path == "/v1.0/me/contactFolders/clients/childFolders":
            return _response(request, {"value": [{"id": "acme", "displayName": "Acme"}]})
        if path.endswith("/childFolders"):
            return _response(request, {"value": []})
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        names = [
            "Contacts",
            "Work",
            "Work › Clients",
            "Work › Clients › Acme",
            "Work › Projects",
            "Zeta",
        ]
        assert [scope.name for scope in scopes] == names
        assert [scope.collection.get("id") for scope in scopes] == [
            None,
            "work",
            "clients",
            "acme",
            "projects",
            "zeta",
        ]
        assert [scope.collection["href"] for scope in scopes] == [
            "/me/contacts",
            "/me/contactFolders/work/contacts",
            "/me/contactFolders/clients/contacts",
            "/me/contactFolders/acme/contacts",
            "/me/contactFolders/projects/contacts",
            "/me/contactFolders/zeta/contacts",
        ]
        child_pages = [
            request for request in requests if request.url.path == "/v1.0/me/contactFolders/work/childFolders"
        ]
        assert len(child_pages) == 2
        assert parse_qs(child_pages[0].url.query.decode())["$top"] == ["100"]
        assert parse_qs(child_pages[1].url.query.decode()) == {"$skiptoken": ["children-page-2"]}
    finally:
        source.close()


def test_graph_contact_scopes_skip_repeated_folder_ids():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/contactFolders":
            return _response(request, {"value": [{"id": "root", "displayName": "Root"}]})
        if request.url.path == "/v1.0/me/contactFolders/root/childFolders":
            return _response(request, {"value": [{"id": "root", "displayName": "Repeated"}]})
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        assert [scope.name for scope in scopes] == ["Contacts", "Root"]
        assert (
            sum(request.url.path == "/v1.0/me/contactFolders/root/childFolders" for request in requests) == 1
        )
    finally:
        source.close()


def test_graph_contact_scopes_stop_at_ten_nested_levels():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/contactFolders":
            return _response(request, {"value": [{"id": "folder-0", "displayName": "Level 0"}]})
        if path.endswith("/childFolders"):
            folder_id = path.rsplit("/", 2)[-2]
            level = int(folder_id.removeprefix("folder-"))
            if level < 11:
                return _response(
                    request,
                    {"value": [{"id": f"folder-{level + 1}", "displayName": f"Level {level + 1}"}]},
                )
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        expected_names = ["Contacts"] + [
            " › ".join(f"Level {level}" for level in range(depth + 1)) for depth in range(11)
        ]
        assert [scope.name for scope in scopes] == expected_names
        assert not any(
            request.url.path == "/v1.0/me/contactFolders/folder-10/childFolders" for request in requests
        )
    finally:
        source.close()


def test_graph_contact_scopes_skip_only_folder_subtree_on_child_404():
    def handler(request):
        path = request.url.path
        if path == "/v1.0/me/contactFolders":
            return _response(
                request,
                {
                    "value": [
                        {"id": "folder-b", "displayName": "B"},
                        {"id": "folder-a", "displayName": "A"},
                    ]
                },
            )
        if path == "/v1.0/me/contactFolders/folder-a/childFolders":
            return _response(request, {"error": {"message": "Folder deleted"}}, status=404)
        if path == "/v1.0/me/contactFolders/folder-b/childFolders":
            return _response(request, {"value": [{"id": "folder-b-child", "displayName": "Child"}]})
        return _response(request, {"value": []})

    source = GraphSource(_endpoint(), "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        assert [scope.name for scope in scopes] == ["Contacts", "A", "B", "B › Child"]
    finally:
        source.close()


def test_graph_contact_child_folder_paths_use_act_as_user_path():
    requests = []
    endpoint = _endpoint()
    endpoint.act_as = "shared@example.com"

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/users/shared@example.com/contactFolders":
            return _response(request, {"value": [{"id": "parent", "displayName": "Parent"}]})
        if request.url.path == "/v1.0/users/shared@example.com/contactFolders/parent/childFolders":
            return _response(request, {"value": [{"id": "child", "displayName": "Child"}]})
        return _response(request, {"value": []})

    source = GraphSource(endpoint, "contacts", transport=httpx.MockTransport(handler)).connect()
    try:
        scopes = source.scopes()
        assert [scope.name for scope in scopes] == ["Contacts", "Parent", "Parent › Child"]
        child_paths = [request.url.path for request in requests if request.url.path.endswith("/childFolders")]
        assert child_paths == [
            "/v1.0/users/shared@example.com/contactFolders/parent/childFolders",
            "/v1.0/users/shared@example.com/contactFolders/child/childFolders",
        ]
        assert scopes[-1].collection["href"] == ("/users/shared@example.com/contactFolders/child/contacts")
    finally:
        source.close()


def test_graph_client_rejects_next_link_to_another_host():
    def handler(request):
        return _response(
            request,
            {
                "value": [],
                "@odata.nextLink": "https://evil.example/v1.0/me/contacts",
            },
        )

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PermanentError, match="graph.microsoft.com"):
            list(client.iter_values("/me/contacts"))
    finally:
        client.close()


@pytest.mark.parametrize(
    ("status", "headers", "payload", "error", "delay"),
    [
        (429, {"Retry-After": "7"}, {"error": {"message": "Slow down"}}, ThrottledError, 7),
        (401, {}, {"error": {"message": "Bad token"}}, AuthError, None),
        (403, {}, {"error": {"code": "Denied", "message": "No permission"}}, PermanentError, None),
        (404, {}, {"error": {"message": "No resource"}}, PermanentError, None),
        (503, {"Retry-After": "11"}, {"error": {"message": "Unavailable"}}, ThrottledError, 11),
        (503, {}, {"error": {"message": "Unavailable"}}, ThrottledError, None),
        (502, {}, {"error": {"message": "Server error"}}, TransientError, None),
    ],
)
def test_graph_client_maps_http_errors(status, headers, payload, error, delay):
    def handler(request):
        return _response(request, payload, status=status, headers=headers)

    provider = TokenProvider()
    endpoint = _endpoint()
    endpoint.token_provider = provider
    client = GraphClient(endpoint, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(error) as caught:
            client.get("/me")
        if delay is not None:
            assert caught.value.retry_after == delay
        elif error is ThrottledError:
            assert caught.value.retry_after is None
        if status == 403:
            assert "No permission" in str(caught.value)
        if status == 404:
            assert "No resource" in str(caught.value)
        if status == 401:
            assert str(caught.value) == "Microsoft Graph rejected the sign-in; sign in again"
            assert provider.calls == 2
    finally:
        client.close()


def test_graph_client_retry_after_http_date():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    retry_at = datetime.now(UTC) + timedelta(seconds=20)
    retry_header = format_datetime(retry_at, usegmt=True)

    def handler(request):
        return _response(request, {}, status=504, headers={"Retry-After": retry_header})

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ThrottledError) as caught:
            client.get("/me")
        assert 0 <= caught.value.retry_after <= 20
    finally:
        client.close()


def test_graph_client_keeps_missing_retry_after_unknown_and_rejects_invalid_json():
    def throttled(request):
        return _response(request, {"error": {"message": "Busy"}}, status=429)

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(throttled))
    try:
        with pytest.raises(ThrottledError) as caught:
            client.get("/me")
        assert caught.value.retry_after is None
    finally:
        client.close()

    def invalid_json(request):
        return httpx.Response(
            200,
            content=b"not json",
            headers={"Content-Type": "application/json"},
            request=request,
        )

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(invalid_json))
    try:
        with pytest.raises(TransientError, match="invalid JSON"):
            client.get("/me")
    finally:
        client.close()


def test_graph_client_requires_token_provider():
    endpoint = Endpoint("graph")
    with pytest.raises(AuthError, match="Sign in to the Microsoft 365 / Outlook account first"):
        GraphClient(endpoint)


def test_graph_client_transfers_binary_data_and_handles_missing_bytes():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET":
            if request.url.path.endswith("/missing/$value"):
                return _response(request, {}, status=404)
            return httpx.Response(
                200,
                content=b"photo",
                headers={"Content-Type": "image/png"},
                request=request,
            )
        assert request.method == "PUT"
        assert request.content == b"photo"
        assert request.headers["Content-Type"] == "image/png"
        return httpx.Response(204, request=request)

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        assert client.get_bytes("/me/contacts/one/photo/$value") == (b"photo", "image/png")
        assert client.get_bytes("/me/contacts/missing/$value") is None
        assert client.put_bytes("/me/contacts/one/photo/$value", b"photo", "image/png") == {}
        assert [request.method for request in requests] == ["GET", "GET", "PUT"]
    finally:
        client.close()


def test_graph_client_upload_session_retries_unauthenticated_chunks():
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return _response(request, {"error": {"message": "Temporary"}}, status=503)
        return httpx.Response(202, request=request)

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(handler))
    try:
        client.upload_session_put("https://upload.example/chunk", b"abcd", 8, 12)
        assert len(requests) == 2
        for request in requests:
            assert "authorization" not in request.headers
            assert request.headers["Content-Range"] == "bytes 8-11/12"
            assert request.headers["Content-Length"] == "4"
            assert request.content == b"abcd"
    finally:
        client.close()


def test_graph_client_upload_session_retries_timeouts_and_rejects_4xx():
    attempts = 0

    def timeout_once(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, request=request)

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(timeout_once))
    try:
        client.upload_session_put("https://upload.example/chunk", b"data", 0, 4)
        assert attempts == 2
    finally:
        client.close()

    def bad_request(request):
        return _response(request, {"error": {"message": "Bad chunk"}}, status=400)

    client = GraphClient(_endpoint(), transport=httpx.MockTransport(bad_request))
    try:
        with pytest.raises(PermanentError, match="HTTP 400"):
            client.upload_session_put("https://upload.example/chunk", b"data", 0, 4)
    finally:
        client.close()


def _calendar_event(event_id, uid, subject, event_type):
    return {
        "id": event_id,
        "iCalUId": uid,
        "subject": subject,
        "type": event_type,
        "start": {"dateTime": "2024-07-01T16:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2024-07-01T17:00:00", "timeZone": "UTC"},
        "originalStartTimeZone": "Pacific Standard Time",
        "originalEndTimeZone": "Pacific Standard Time",
        "isAllDay": False,
        "changeKey": f"{event_id}-change",
        "lastModifiedDateTime": "2024-06-01T12:00:00Z",
    }


def test_graph_calendar_expands_only_series_masters_and_requests_event_fields():
    requests = []
    master = _calendar_event("series-1", "series-uid", "Series", "seriesMaster")
    master["recurrence"] = {
        "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
        "range": {"type": "numbered", "numberOfOccurrences": 5},
    }
    master["exceptionOccurrences"] = [
        {
            **_calendar_event("exception-1", "exception-uid", "Moved", "exception"),
            "originalStart": "2024-07-08T16:00:00Z",
        }
    ]
    master["cancelledOccurrences"] = ["OID.series-1.2024-07-15"]
    single = _calendar_event("single-1", "single-uid", "Single", "singleInstance")

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events":
            query = parse_qs(request.url.query.decode())
            assert query["$top"] == ["100"]
            assert query["$select"] == [EVENT_FIELDS]
            assert request.headers["Prefer"] == 'outlook.body-content-type="text"'
            return _response(request, {"value": [master, single]})
        if path == "/v1.0/me/events/series-1":
            query = parse_qs(request.url.query.decode())
            assert query["$expand"] == ["exceptionOccurrences"]
            assert query["$select"] == [f"{EVENT_FIELDS},exceptionOccurrences,cancelledOccurrences"]
            assert request.headers["Prefer"] == 'outlook.body-content-type="text"'
            return _response(request, master)
        return _response(request, {})

    source = GraphSource(_endpoint(), "calendars", transport=httpx.MockTransport(handler)).connect()
    try:
        [scope] = source.scopes()
        assert scope.name == "Personal"
        connection_checks = [
            request
            for request in requests
            if request.url.path == "/v1.0/me/calendars"
            and parse_qs(request.url.query.decode()).get("$top") == ["1"]
        ]
        assert len(connection_checks) == 1
        assert parse_qs(connection_checks[0].url.query.decode()) == {
            "$top": ["1"],
            "$select": ["id"],
        }
        items = list(source.items(scope))
        assert [item.uid for item in items] == ["series-uid", "single-uid"]
        assert [(item.ref, item.etag) for item in items] == [
            ("series-1", "series-1-change"),
            ("single-1", "single-1-change"),
        ]
        detail_requests = [request for request in requests if request.url.path == "/v1.0/me/events/series-1"]
        assert len(detail_requests) == 1
        assert all(request.url.path != "/v1.0/me/events/single-1" for request in requests)
        assert not any("/attachments" in request.url.path for request in requests)
        assert b"RECURRENCE-ID" in items[0].data
        assert b"EXDATE" in items[0].data
    finally:
        source.close()


def test_graph_source_lists_attachment_metadata_and_materializes_eligible_files(caplog):
    event = {**_calendar_event("event-1", "event-uid", "Subject", "singleInstance"), "hasAttachments": True}
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": [event]})
        if path == "/v1.0/me/events/event-1/attachments":
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": "good",
                            "name": "agenda.txt",
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "contentType": "text/plain",
                            "size": 3,
                        },
                        {
                            "id": "inline",
                            "name": "inline.png",
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "isInline": True,
                            "size": 3,
                        },
                        {
                            "id": "item",
                            "name": "item",
                            "@odata.type": "#microsoft.graph.itemAttachment",
                            "size": 3,
                        },
                        {
                            "id": "large",
                            "name": "large.bin",
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "size": 25 * 1024 * 1024 + 1,
                        },
                        {
                            "id": "deleted",
                            "name": "deleted.txt",
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "contentType": "text/plain",
                            "size": 3,
                        },
                    ]
                },
            )
        if path == "/v1.0/me/events/event-1/attachments/good":
            return _response(
                request,
                {"name": "agenda.txt", "contentType": "text/plain", "contentBytes": "YWJj"},
            )
        if path == "/v1.0/me/events/event-1/attachments/deleted":
            return _response(request, {"error": {"message": "missing"}}, status=404)
        return _response(request, {})

    source = GraphSource(_endpoint(), "calendars", transport=httpx.MockTransport(handler)).connect()
    try:
        [scope] = source.scopes()
        with caplog.at_level("WARNING"):
            [item] = list(source.items(scope))
        assert graph_attachment_placeholders(item.data) == [
            (
                f"{GRAPH_ATTACHMENT_PREFIX}event-1/deleted",
                "deleted.txt",
                "text/plain",
                3,
            ),
            (
                f"{GRAPH_ATTACHMENT_PREFIX}event-1/good",
                "agenda.txt",
                "text/plain",
                3,
            ),
        ]
        assert "Subject (event-1)" in caplog.text
        assert "inline attachments are not copied" in caplog.text
        assert "only file attachments are copied" in caplog.text
        assert "25 MiB limit" in caplog.text
        listing_requests = [
            request.url.path for request in requests if "/events/event-1/attachments" in request.url.path
        ]
        assert listing_requests == ["/v1.0/me/events/event-1/attachments"]
        [metadata_request] = [
            request for request in requests if request.url.path == "/v1.0/me/events/event-1/attachments"
        ]
        assert parse_qs(metadata_request.url.query.decode())["$select"] == [
            "id,name,contentType,size,isInline"
        ]

        with caplog.at_level("WARNING"):
            materialized = source.materialize(item.data)
        expected = event_to_ics(event, attachments=[("agenda.txt", "text/plain", b"abc")])
        assert ics_to_graph_event(materialized)[3] == ics_to_graph_event(expected)[3]
        assert not graph_attachment_placeholders(materialized)
        assert "attachment was deleted before it could be downloaded" in caplog.text
        attachment_paths = [
            request.url.path for request in requests if "/events/event-1/attachments" in request.url.path
        ]
        assert attachment_paths == [
            "/v1.0/me/events/event-1/attachments",
            "/v1.0/me/events/event-1/attachments/deleted",
            "/v1.0/me/events/event-1/attachments/good",
        ]
    finally:
        source.close()


def test_graph_source_materializes_placeholder_when_folding_splits_prefix():
    event = _calendar_event("event-1", "event-uid", "Subject", "singleInstance")
    name = "n" * 56 + ".pdf"
    content_type = "application/" + "x" * 68
    uri = f"{GRAPH_ATTACHMENT_PREFIX}event-1/attachment-1"
    data = event_to_ics(
        event,
        attachment_placeholders=[(name, content_type, 3, uri)],
    )
    assert GRAPH_ATTACHMENT_PREFIX.encode("ascii") not in data

    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/events/event-1/attachments/attachment-1":
            return _response(
                request,
                {"name": name, "contentType": content_type, "contentBytes": "YWJj"},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    source = GraphSource(_endpoint(), "calendars", transport=httpx.MockTransport(handler)).connect()
    try:
        assert graph_attachment_placeholders(data) == [(uri, name, content_type, 3)]
        materialized = source.materialize(data)
        assert ics_to_graph_event(materialized)[3] == [(name, content_type, b"abc")]
        assert not graph_attachment_placeholders(materialized)
        assert [request.url.path for request in requests] == [
            "/v1.0/me/calendars",
            "/v1.0/me/events/event-1/attachments/attachment-1",
        ]
    finally:
        source.close()


def test_graph_source_drops_attachment_that_exceeds_limit_after_download(monkeypatch, caplog):
    monkeypatch.setattr("emailsync.dav.graph_source.MAX_ATTACHMENT_BYTES", 3)
    event = {**_calendar_event("event-1", "event-uid", "Subject", "singleInstance"), "hasAttachments": True}

    def handler(request):
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": [event]})
        if path == "/v1.0/me/events/event-1/attachments":
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": "oversize",
                            "name": "oversize.txt",
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "contentType": "text/plain",
                            "size": 3,
                        }
                    ]
                },
            )
        if path == "/v1.0/me/events/event-1/attachments/oversize":
            return _response(
                request,
                {"name": "oversize.txt", "contentType": "text/plain", "contentBytes": "YWJjZA=="},
            )
        return _response(request, {})

    source = GraphSource(_endpoint(), "calendars", transport=httpx.MockTransport(handler)).connect()
    try:
        [scope] = source.scopes()
        [item] = list(source.items(scope))
        with caplog.at_level("WARNING"):
            materialized = source.materialize(item.data)
        assert ics_to_graph_event(materialized)[3] == []
        assert not graph_attachment_placeholders(materialized)
        assert "file exceeds" in caplog.text
    finally:
        source.close()


def test_graph_source_event_attachments_option_disables_downloads():
    event = {**_calendar_event("event-1", "event-uid", "Subject", "singleInstance"), "hasAttachments": True}
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": [event]})
        if "/attachments" in request.url.path:
            raise AssertionError("attachments must not be requested when disabled")
        return _response(request, {})

    source = GraphSource(
        _endpoint(),
        "calendars",
        transport=httpx.MockTransport(handler),
        graph_event_attachments=False,
    ).connect()
    try:
        [scope] = source.scopes()
        [item] = list(source.items(scope))
        assert ics_to_graph_event(item.data)[3] == []
        assert source.materialize(item.data) == item.data
        assert not any("/attachments" in request.url.path for request in requests)
    finally:
        source.close()


def test_graph_source_writes_are_read_only():
    source = GraphSource(_endpoint(), "contacts")
    for method, args in (
        (source.put, ({}, "person.vcf", b"data")),
        (source.update, ({}, "person", "etag", b"data")),
        (source.delete, ("person", "etag")),
        (source.get, ("person",)),
    ):
        with pytest.raises(
            PermanentError,
            match="Microsoft 365 / Outlook contacts and calendars are read-only in Email Sync",
        ):
            method(*args)


def test_graph_source_factory_passes_photo_option():
    source = _make_source(
        _endpoint(),
        "contacts",
        Options(graph_contact_photos=False, graph_event_attachments=False),
    )

    assert source.graph_contact_photos is False
    assert source.graph_event_attachments is False


def _job_config(kind, source, options=None):
    endpoints = {
        "mail": {"source": None, "dest": None},
        "contacts": {"source": None, "dest": None},
        "calendars": {"source": None, "dest": None},
    }
    endpoints[kind] = {
        "source": source,
        "dest": Endpoint(
            "carddav" if kind == "contacts" else "caldav",
            url="https://destination.example",
            username="destination",
        ),
    }
    return JobConfig("Graph migration", endpoints, options or Options())


@pytest.mark.parametrize("kind", ("contacts", "calendars"))
def test_job_config_accepts_graph_source_requires_account_and_excludes_two_way(kind):
    good = _job_config(kind, Endpoint("graph", account_id=12))
    assert good.validate() == []
    assert Endpoint("graph", username="Alice").describe() == "Microsoft 365 / Outlook Alice"

    missing_account = _job_config(kind, Endpoint("graph"))
    assert (
        "Microsoft 365 / Outlook contacts and calendars need a saved Microsoft 365 / Outlook account."
        in missing_account.validate()
    )

    two_way = _job_config(
        kind,
        Endpoint("graph", account_id=12),
        Options(two_way=True, sync_interval_minutes=5),
    )
    assert two_way.two_way_kinds() == []


class _PipelineDestination:
    def __init__(self, _endpoint, kind, state):
        self.kind = kind
        self.state = state
        collection_name = "Contacts" if kind == "contacts" else "Personal"
        self.collections = [{"href": collection_name, "displayname": collection_name}]

    def connect(self):
        return self

    def close(self):
        pass

    def reconnect(self):
        return self

    def items(self, collection, strict=False):
        return list(self.state.setdefault(collection["href"], []))

    def create_collection(self, name):
        collection = {"href": name, "displayname": name}
        self.collections.append(collection)
        return collection

    def put(self, collection, filename, data):
        from emailsync.dav.source import DavItem
        from emailsync.dav.vobjects import content_hash

        uid = filename.rsplit(".", 1)[0]
        item = DavItem(
            uid,
            data,
            "pipeline:" + content_hash(data),
            ref=f"{collection['href']}/{filename}",
            etag='"1"',
        )
        self.state.setdefault(collection["href"], []).append(item)
        return item.ref

    def update(self, _collection, ref, _etag, data):
        from emailsync.dav.vobjects import content_hash

        self.state["updates"].append(ref)
        item = next(
            item
            for values in self.state.values()
            if isinstance(values, list)
            for item in values
            if getattr(item, "ref", None) == ref
        )
        item.data = data
        item.fingerprint = "pipeline:" + content_hash(data)
        item.etag = f'"{len(self.state["updates"]) + 1}"'
        return True

    def get(self, ref):
        item = next(
            item
            for values in self.state.values()
            if isinstance(values, list)
            for item in values
            if getattr(item, "ref", None) == ref
        )
        return item.etag, item.data.decode("utf-8")


def test_graph_source_pipeline_copies_and_resumes_contacts_and_recurring_events(tmp_path, monkeypatch):
    from emailsync.dav.pipeline import DavMigration

    subject = {"value": "Planning"}
    destination_state = {"Contacts": [], "Personal": [], "updates": []}
    contact = {
        "id": "person-1",
        "changeKey": "person-v1",
        "displayName": "Person",
        "emailAddresses": [{"address": "person@example.com"}],
    }
    calendar_master = _calendar_event("series-1", "series-uid", "Planning", "seriesMaster")
    calendar_master["recurrence"] = {
        "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
        "range": {"type": "numbered", "numberOfOccurrences": 5},
    }

    def handler(request):
        path = request.url.path
        if path == "/v1.0/me/contactFolders":
            return _response(request, {"value": []})
        if path.endswith("/childFolders"):
            return _response(request, {"value": []})
        if path == "/v1.0/me/contacts":
            return _response(request, {"value": [contact]})
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events":
            return _response(
                request,
                {"value": [{"id": "series-1", "type": "seriesMaster"}]},
            )
        if path == "/v1.0/me/events/series-1":
            detail = {
                **calendar_master,
                "subject": subject["value"],
                "exceptionOccurrences": [],
                "cancelledOccurrences": [],
            }
            return _response(request, detail)
        return _response(request, {})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "emailsync.dav.pipeline.GraphSource",
        lambda endpoint, kind, graph_contact_photos=True, graph_event_attachments=True: GraphSource(
            endpoint,
            kind,
            transport=transport,
            graph_contact_photos=graph_contact_photos,
            graph_event_attachments=graph_event_attachments,
        ),
    )

    for kind, db_name in (("contacts", "contacts.db"), ("calendars", "calendars.db")):
        store = db.Store(tmp_path / db_name)
        job_id = store.create_job(f"Graph {kind}", {}, None)
        source_endpoint = _endpoint()
        source_endpoint.url = "https://graph.microsoft.com/v1.0"
        config = _job_config(kind, source_endpoint, Options(verify=False))

        def migration(store=store, job_id=job_id, kind=kind, config=config):
            return DavMigration(
                store,
                job_id,
                kind,
                config,
                RunControl(),
                source_factory=None,
                dest_factory=lambda endpoint, dest_kind: _PipelineDestination(
                    endpoint, dest_kind, destination_state
                ),
            ).run()

        assert migration().status == "completed"
        first = store.get_tasks(job_id)[0]
        assert first["copied"] == 1
        if kind == "calendars":
            assert b"RRULE:FREQ=WEEKLY" in destination_state["Personal"][0].data

        assert migration().status == "completed"
        second = store.get_tasks(job_id)[0]
        assert second["already"] == 1
        assert second["updated"] == 0

        if kind == "calendars":
            subject["value"] = "Planning changed"
            assert migration().status == "completed"
            third = store.get_tasks(job_id)[0]
            assert third["updated"] == 1
            assert destination_state["updates"] == ["Personal/series-uid.ics"]
            assert b"SUMMARY:Planning changed" in destination_state["Personal"][0].data


def test_graph_source_pipeline_materializes_attachments_only_for_real_writes(tmp_path, monkeypatch):
    from emailsync.dav.pipeline import DavMigration
    from emailsync.dav.vobjects import content_hash

    event = {
        **_calendar_event("event-1", "event-uid", "Planning", "singleInstance"),
        "hasAttachments": True,
    }
    downloads = 0

    def handler(request):
        nonlocal downloads
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": [event]})
        if path == "/v1.0/me/events/event-1/attachments":
            assert parse_qs(request.url.query.decode())["$select"] == ["id,name,contentType,size,isInline"]
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": "attachment-1",
                            "name": "agenda.txt",
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "contentType": "text/plain",
                            "size": 3,
                        }
                    ]
                },
            )
        if path == "/v1.0/me/events/event-1/attachments/attachment-1":
            downloads += 1
            return _response(
                request,
                {"name": "agenda.txt", "contentType": "text/plain", "contentBytes": "YWJj"},
            )
        return _response(request, {})

    transport = httpx.MockTransport(handler)
    source_endpoint = _endpoint()
    source_endpoint.url = "https://graph.microsoft.com/v1.0"
    probe = GraphSource(source_endpoint, "calendars", transport=transport).connect()
    try:
        [scope] = probe.scopes()
        [source_item] = probe.items(scope)
        placeholder_hash = content_hash(source_item.data)
        assert graph_attachment_placeholders(source_item.data)
        assert downloads == 0
    finally:
        probe.close()

    monkeypatch.setattr(
        "emailsync.dav.pipeline.GraphSource",
        lambda endpoint, kind, graph_contact_photos=True, graph_event_attachments=True: GraphSource(
            endpoint,
            kind,
            transport=transport,
            graph_contact_photos=graph_contact_photos,
            graph_event_attachments=graph_event_attachments,
        ),
    )

    store = db.Store(tmp_path / "attachments.db")
    job_id = store.create_job("Graph calendars", {}, None)
    config = _job_config("calendars", source_endpoint, Options(verify=False))
    destination_state = {"Personal": [], "updates": []}

    def migration(config=config, state=destination_state):
        return DavMigration(
            store,
            job_id,
            "calendars",
            config,
            RunControl(),
            dest_factory=lambda endpoint, kind: _PipelineDestination(endpoint, kind, state),
        ).run()

    assert migration().status == "completed"
    assert downloads == 1
    [written] = destination_state["Personal"]
    assert ics_to_graph_event(written.data)[3] == [("agenda.txt", "text/plain", b"abc")]
    assert not graph_attachment_placeholders(written.data)
    row = store.ledger_get_many(job_id, "calendars", ["Personal|event-uid"])["Personal|event-uid"]
    assert json.loads(row["info"])["hash"] == placeholder_hash

    assert migration().status == "completed"
    assert downloads == 1
    assert len(destination_state["Personal"]) == 1
    assert store.get_tasks(job_id)[0]["already"] == 1

    dry_store = db.Store(tmp_path / "attachments-dry-run.db")
    dry_job_id = dry_store.create_job("Graph calendars dry run", {}, None)
    dry_config = _job_config("calendars", source_endpoint, Options(dry_run=True, verify=False))
    dry_destination_state = {"Personal": [], "updates": []}
    dry_result = DavMigration(
        dry_store,
        dry_job_id,
        "calendars",
        dry_config,
        RunControl(),
        dest_factory=lambda endpoint, kind: _PipelineDestination(
            endpoint,
            kind,
            dry_destination_state,
        ),
    ).run()
    assert dry_result.status == "completed"
    assert downloads == 1
    assert dry_destination_state["Personal"] == []
