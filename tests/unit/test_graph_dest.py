import json
from urllib.parse import parse_qs

import httpx
import pytest

from emailsync.connectors.graph import (
    GraphBadRequestError,
    GraphClient,
    GraphPreconditionFailedError,
)
from emailsync.dav.graph_convert import UID_PROPERTY_ID, contact_to_vcard, vcard_to_graph_contact
from emailsync.dav.graph_dest import GraphContactsDestination
from emailsync.dav.pipeline import DavMigration
from emailsync.db import Store
from emailsync.errors import PermanentError
from emailsync.jobs.control import RunControl
from emailsync.jobs.retry import retry_call
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.dav.vobjects import vcard_info


class TokenStub:
    def token(self):
        return "graph-token"


class NoWaitControl:
    stopped = False
    aborted = False

    def __init__(self):
        self.throttles = []

    def wait_throttle(self, _on_wait=None):
        return False

    def throttle(self, seconds):
        self.throttles.append(seconds)

    def sleep(self, _seconds):
        return False


def _response(request, payload=None, status=200, headers=None):
    return httpx.Response(status, json=payload or {}, headers=headers, request=request)


def _client(transport):
    endpoint = Endpoint(
        "graph",
        url="https://graph.microsoft.com/v1.0",
    )
    endpoint.token_provider = TokenStub()
    return GraphClient(endpoint, transport=transport)


def _endpoint(act_as=""):
    endpoint = Endpoint(
        "graph",
        act_as=act_as,
        url="https://graph.microsoft.com/v1.0",
    )
    endpoint.token_provider = TokenStub()
    return endpoint


def _destination(handler, act_as=""):
    return GraphContactsDestination(
        _endpoint(act_as),
        transport=httpx.MockTransport(handler),
    )


def test_vcard_3_maps_contact_fields_and_escaped_values():
    data = (
        b"BEGIN:VCARD\r\n"
        b"VERSION:3.0\r\n"
        b"FN:Jane \r\n Doe\r\n"
        b"N:Doe;Jane;Quinn;Dr.;III\r\n"
        b"NICKNAME:Janie\r\n"
        b'EMAIL;TYPE=work;X-EMAIL-NAME="Jane Doe":jane@example.test\r\n'
        b"TEL;TYPE=CELL,VOICE:+1-555-1000\r\n"
        b"TEL;TYPE=WORK;TYPE=VOICE:+1-555-1001\r\n"
        b"TEL;TYPE=HOME:+1-555-1002\r\n"
        b"ADR;TYPE=HOME:;Apt 4;1 Main St;Boston;MA;02110;USA\r\n"
        b"ADR;TYPE=WORK:;;2 Office Way;Boston;MA;02111;USA\r\n"
        b"ORG:Example\\; Inc.;Research\r\n"
        b"TITLE:Director\r\n"
        b"ROLE:Engineer\r\n"
        b"BDAY:19851203\r\n"
        b"NOTE:Line one\\nLine two\\, with\\; punctuation\r\n"
        b"URL:https://example.test/jane\r\n"
        b"CATEGORIES:Friends,Family\\, close\r\n"
        b"IMPP:xmpp:jane@example.test\r\n"
        b"X-AIM:jane-aim\r\n"
        b"END:VCARD\r\n"
    )

    contact = vcard_to_graph_contact(data)

    assert contact["displayName"] == "Jane Doe"
    assert (contact["surname"], contact["givenName"], contact["middleName"]) == (
        "Doe",
        "Jane",
        "Quinn",
    )
    assert (contact["title"], contact["generation"], contact["nickName"]) == ("Dr.", "III", "Janie")
    assert contact["emailAddresses"] == [{"address": "jane@example.test", "name": "Jane Doe"}]
    assert contact["mobilePhone"] == "+1-555-1000"
    assert contact["businessPhones"] == ["+1-555-1001"]
    assert contact["homePhones"] == ["+1-555-1002"]
    assert contact["homeAddress"] == {
        "street": "1 Main St\nApt 4",
        "city": "Boston",
        "state": "MA",
        "postalCode": "02110",
        "countryOrRegion": "USA",
    }
    assert contact["businessAddress"]["street"] == "2 Office Way"
    assert contact["companyName"] == "Example; Inc."
    assert contact["department"] == "Research"
    assert contact["jobTitle"] == "Director"
    assert contact["profession"] == "Engineer"
    assert contact["birthday"] == "1985-12-03T00:00:00Z"
    assert contact["personalNotes"] == "Line one\nLine two, with; punctuation"
    assert contact["businessHomePage"] == "https://example.test/jane"
    assert contact["categories"] == ["Friends", "Family, close"]
    assert contact["imAddresses"] == ["xmpp:jane@example.test", "jane-aim"]


def test_vcard_4_quoted_type_and_duplicate_addresses():
    data = (
        b"BEGIN:VCARD\n"
        b"VERSION:4.0\n"
        b"FN:Alex Example\n"
        b"EMAIL;TYPE=home:alex@example.test\n"
        b"EMAIL;TYPE=work:alex.work@example.test\n"
        b"EMAIL;TYPE=other:alex.other@example.test\n"
        b"EMAIL:alex.extra@example.test\n"
        b'TEL;TYPE="cell,voice":+1-555-2000\n'
        b"TEL;TYPE=mobile:+1-555-2001\n"
        b"ADR;TYPE=work:;;First Street;City;ST;10000;US\n"
        b"ADR;TYPE=work:;;Second Street;City;ST;10001;US\n"
        b"END:VCARD\n"
    )

    contact = vcard_to_graph_contact(data)

    assert [row["address"] for row in contact["emailAddresses"]] == [
        "alex@example.test",
        "alex.work@example.test",
        "alex.other@example.test",
    ]
    assert contact["mobilePhone"] == "+1-555-2000"
    assert contact["businessPhones"] == ["+1-555-2001"]
    assert contact["businessAddress"]["street"] == "First Street"
    assert contact["otherAddress"]["street"] == "Second Street"
    assert contact["birthday"] is None
    assert "Additional details (imported):\nEMAIL: alex.extra@example.test" in contact["personalNotes"]


def test_vcard_overflow_and_yearless_birthday_are_preserved_in_notes():
    data = (
        b"BEGIN:VCARD\n"
        b"VERSION:3.0\n"
        b"FN:Overflow\n"
        b"EMAIL:a@example.test\n"
        b"EMAIL:b@example.test\n"
        b"EMAIL:c@example.test\n"
        b"EMAIL:d@example.test\n"
        b"URL:https://one.example.test\n"
        b"URL:https://two.example.test\n"
        b"IMPP:one\n"
        b"IMPP:two\n"
        b"IMPP:three\n"
        b"IMPP:four\n"
        b"BDAY:--0102\n"
        b"END:VCARD\n"
    )

    contact = vcard_to_graph_contact(data)
    notes = contact["personalNotes"]

    assert len(contact["emailAddresses"]) == 3
    assert contact["businessHomePage"] == "https://one.example.test"
    assert contact["imAddresses"] == ["one", "two", "three"]
    assert notes.startswith("Additional details (imported):")
    assert "EMAIL: d@example.test" in notes
    assert "URL: https://two.example.test" in notes
    assert "IMPP: four" in notes
    assert "BDAY: --0102" in notes


def test_quotes_in_vcard_values_do_not_change_component_splitting():
    data = (
        b"BEGIN:VCARD\n"
        b"VERSION:3.0\n"
        b'FN:O"Brien\n'
        b'N:O"Brien;Pat;;;\n'
        b'ADR:;;12 "B" St;City;ST;10000;US\n'
        b'ORG:Acme "Labs";Research "West"\n'
        b'CATEGORIES:Friend "A",Colleague "B"\n'
        b"END:VCARD\n"
    )

    contact = vcard_to_graph_contact(data)

    assert contact["surname"] == 'O"Brien'
    assert contact["givenName"] == "Pat"
    assert contact["otherAddress"] == {
        "street": '12 "B" St',
        "city": "City",
        "state": "ST",
        "postalCode": "10000",
        "countryOrRegion": "US",
    }
    assert contact["companyName"] == 'Acme "Labs"'
    assert contact["department"] == 'Research "West"'
    assert contact["categories"] == ['Friend "A"', 'Colleague "B"']


def test_graph_contact_vcard_round_trip_preserves_mapped_fields():
    original = {
        "id": "uid-1",
        "displayName": "Jane Doe",
        "surname": "Doe",
        "givenName": "Jane",
        "middleName": "Quinn",
        "title": "Dr.",
        "generation": "III",
        "nickName": "Janie",
        "emailAddresses": [
            {"address": "jane@example.test", "name": "Smith: Sales"},
            {"address": "jane.work@example.test", "name": "Jane's work"},
            {"address": "jane.other@example.test", "name": ""},
        ],
        "businessPhones": ["+1-555-1001"],
        "homePhones": ["+1-555-1002"],
        "mobilePhone": "+1-555-1000",
        "homeAddress": {
            "street": "1 Main St\nApt 4",
            "city": "Boston",
            "state": "MA",
            "postalCode": "02110",
            "countryOrRegion": "USA",
        },
        "businessAddress": {
            "street": "2 Office Way",
            "city": "Boston",
            "state": "MA",
            "postalCode": "02111",
            "countryOrRegion": "USA",
        },
        "otherAddress": {
            "street": "3 Other Way",
            "city": "Cambridge",
            "state": "MA",
            "postalCode": "02139",
            "countryOrRegion": "USA",
        },
        "companyName": "Example, Inc.",
        "department": "Research",
        "jobTitle": "Director",
        "profession": "Engineer",
        "birthday": "1985-12-03T00:00:00Z",
        "personalNotes": "Line one\nLine two",
        "businessHomePage": "https://example.test/jane",
        "categories": ["Friends", "Family, close"],
        "imAddresses": ["xmpp:jane@example.test", "jane-aim"],
    }

    converted = vcard_to_graph_contact(contact_to_vcard(original).encode())

    for field in (
        "displayName",
        "surname",
        "givenName",
        "middleName",
        "title",
        "generation",
        "nickName",
        "emailAddresses",
        "businessPhones",
        "homePhones",
        "mobilePhone",
        "homeAddress",
        "businessAddress",
        "otherAddress",
        "companyName",
        "department",
        "jobTitle",
        "profession",
        "birthday",
        "personalNotes",
        "businessHomePage",
        "categories",
        "imAddresses",
    ):
        assert converted[field] == original.get(field, "" if isinstance(converted[field], str) else [])


@pytest.mark.parametrize("status", (429, 503))
def test_graph_post_retries_only_throttling_with_retry_after(status):
    requests = []
    responses = [
        lambda request: _response(
            request,
            {"error": {"message": "throttled"}},
            status=status,
            headers={"Retry-After": "0"},
        ),
        lambda request: _response(request, {"id": "contact-1"}, status=201),
    ]

    def handler(request):
        requests.append(request)
        return responses.pop(0)(request)

    client = _client(httpx.MockTransport(handler))
    control = NoWaitControl()
    try:
        created = retry_call(
            lambda: client.post("/me/contacts", {"displayName": "Jane"}),
            control,
            attempts=2,
        )
        assert created == {"id": "contact-1"}
        assert len(requests) == 2
        assert control.throttles == [0.0]
    finally:
        client.close()


@pytest.mark.parametrize("failure", ("server", "timeout", "missing_retry_after"))
def test_graph_post_does_not_retry_uncertain_outcomes(failure):
    requests = []

    def handler(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("response timed out", request=request)
        status = 503 if failure == "missing_retry_after" else 500
        return _response(request, {"error": {"message": "failed"}}, status=status)

    client = _client(httpx.MockTransport(handler))
    try:
        with pytest.raises(PermanentError):
            retry_call(
                lambda: client.post("/me/contacts", {"displayName": "Jane"}),
                NoWaitControl(),
                attempts=3,
            )
        assert len(requests) == 1
    finally:
        client.close()


def test_graph_post_does_not_retry_invalid_success_response():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(201, content=b"not json", request=request)

    client = _client(httpx.MockTransport(handler))
    try:
        with pytest.raises(PermanentError, match="outcome is unknown"):
            retry_call(
                lambda: client.post("/me/contacts", {"displayName": "Jane"}),
                NoWaitControl(),
                attempts=3,
            )
        assert len(requests) == 1
    finally:
        client.close()


def test_graph_get_throttling_behavior_is_unchanged():
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return _response(request, {"error": {"message": "throttled"}}, status=503)
        return _response(request, {"value": []})

    client = _client(httpx.MockTransport(handler))
    try:
        result = retry_call(lambda: client.get("/me/contacts"), NoWaitControl(), attempts=2)
        assert result == {"value": []}
        assert len(requests) == 2
    finally:
        client.close()


@pytest.mark.parametrize(
    ("status", "error_type"),
    ((400, GraphBadRequestError), (412, GraphPreconditionFailedError)),
)
def test_graph_write_errors_are_typed(status, error_type):
    client = _client(
        httpx.MockTransport(lambda request: _response(request, {"error": {"message": "bad"}}, status=status))
    )
    try:
        with pytest.raises(error_type):
            client.patch("/me/contacts/contact-1", {})
    finally:
        client.close()


def test_graph_destination_discovers_nested_collections_in_order():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/contactFolders":
            if parse_qs(request.url.query.decode()).get("$top") == ["1"]:
                return _response(request, {"value": []})
            return _response(
                request,
                {
                    "value": [
                        {"id": "zeta", "displayName": "Zeta"},
                        {"id": "work", "displayName": "Work"},
                    ]
                },
            )
        if path == "/v1.0/me/contactFolders/work/childFolders":
            return _response(
                request,
                {
                    "value": [
                        {"id": "projects", "displayName": "Projects"},
                        {"id": "clients", "displayName": "Clients"},
                    ]
                },
            )
        if path == "/v1.0/me/contactFolders/clients/childFolders":
            return _response(request, {"value": [{"id": "acme", "displayName": "Acme"}]})
        if path.endswith("/childFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        assert destination.direct is False
        assert [item["displayname"] for item in destination.collections] == [
            "Contacts",
            "Work",
            "Work › Clients",
            "Work › Clients › Acme",
            "Work › Projects",
            "Zeta",
        ]
        assert [item["href"] for item in destination.collections] == [
            "/me/contacts",
            "/me/contactFolders/work/contacts",
            "/me/contactFolders/clients/contacts",
            "/me/contactFolders/acme/contacts",
            "/me/contactFolders/projects/contacts",
            "/me/contactFolders/zeta/contacts",
        ]
        assert destination.collections[2]["folder_id"] == "clients"
    finally:
        destination.close()


def test_graph_destination_uses_act_as_user_path_for_nested_folders():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": [{"id": "folder-1", "displayName": "Shared"}]})
        if request.url.path.endswith("/childFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler, act_as="shared@example.test").connect()
    try:
        child_path = "/v1.0/users/shared@example.test/contactFolders/folder-1/childFolders"
        assert any(request.url.path == child_path for request in requests)
        assert destination.collections[1]["href"] == (
            "/users/shared@example.test/contactFolders/folder-1/contacts"
        )
        assert not any(request.url.path.startswith("/v1.0/me/") for request in requests)
    finally:
        destination.close()


def test_graph_destination_creates_only_missing_nested_collection_levels():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return _response(request, {"id": "child-id", "displayName": "B"}, status=201)
        path = request.url.path
        if path.endswith("/contactFolders"):
            return _response(request, {"value": [{"id": "parent-id", "displayName": "A"}]})
        if path.endswith("/childFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        created = destination.create_collection("A › B")
        assert created["displayname"] == "A › B"
        assert created["id"] == "child-id"
        assert created["href"] == "/me/contactFolders/child-id/contacts"
        posts = [request for request in requests if request.method == "POST"]
        assert len(posts) == 1
        assert posts[0].url.path == "/v1.0/me/contactFolders/parent-id/childFolders"
        assert posts[0].content == b'{"displayName":"B"}'
        assert destination.create_collection("Contacts")["id"] is None
    finally:
        destination.close()


def test_graph_destination_reuses_nested_folder_under_disambiguated_contacts_parent():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/contactFolders"):
            return _response(request, {"value": [{"id": "contacts-id", "displayName": "Contacts"}]})
        if path.endswith("/contacts-id/childFolders"):
            return _response(request, {"value": [{"id": "clients-id", "displayName": "Clients"}]})
        if path.endswith("/clients-id/childFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        assert next(
            collection
            for collection in destination.collections
            if collection["id"] == "contacts-id"
        )["displayname"] == "Contacts (2)"
        existing = next(
            collection for collection in destination.collections if collection["id"] == "clients-id"
        )
        assert existing["path_parts"] == ("Contacts", "Clients")

        assert destination.create_collection("Contacts › Clients") is existing
        assert destination.create_collection("contacts › CLIENTS") is existing
        assert not any(request.method == "POST" for request in requests)
    finally:
        destination.close()


def test_graph_destination_items_use_extended_uid():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if path == "/v1.0/me/contacts":
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": "graph-id",
                            "changeKey": "change-1",
                            "@odata.etag": 'W/"abc"',
                            "displayName": "Imported",
                            "singleValueExtendedProperties": [
                                {"id": UID_PROPERTY_ID, "value": "abc\\,def"}
                            ],
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        collection = destination.collections[0]
        items = destination.items(collection)
        assert len(items) == 1
        assert items[0].uid == "abc\\,def"
        assert items[0].ref == "graph-id"
        assert items[0].etag == 'W/"abc"'
        assert b"UID:abc\\,def" in items[0].data
        expanded = next(request for request in requests if request.url.path == "/v1.0/me/contacts")
        query = parse_qs(expanded.url.query.decode())
        assert query["$top"] == ["100"]
        assert UID_PROPERTY_ID in query["$expand"][0]
    finally:
        destination.close()


def test_graph_destination_falls_back_to_graph_ids_on_expand_400_once(caplog):
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if path == "/v1.0/me/contacts":
            if "$expand" in parse_qs(request.url.query.decode()):
                return _response(request, {"error": {"message": "expand unsupported"}}, status=400)
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": "graph-id",
                            "changeKey": "change-1",
                            "@odata.etag": 'W/"fallback"',
                            "displayName": "Imported",
                            "singleValueExtendedProperties": [{"id": UID_PROPERTY_ID, "value": "source-uid"}],
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        collection = destination.collections[0]
        with caplog.at_level("WARNING"):
            first = destination.items(collection)
            second = destination.items(collection)
        assert len(first) == len(second) == 1
        assert first[0].uid == "graph-id"
        assert first[0].ref == "graph-id"
        assert first[0].etag == 'W/"fallback"'
        assert b"UID:graph-id" in first[0].data
        assert sum("rejected the contact UID expansion" in record.message for record in caplog.records) == 1
        expanded = [
            request
            for request in requests
            if request.url.path == "/v1.0/me/contacts" and "$expand" in parse_qs(request.url.query.decode())
        ]
        unexpanded = [
            request
            for request in requests
            if request.url.path == "/v1.0/me/contacts"
            and "$expand" not in parse_qs(request.url.query.decode())
        ]
        assert len(expanded) == 1
        assert len(unexpanded) == 2
    finally:
        destination.close()


def test_graph_destination_put_includes_vcard_uid_property_and_returns_id():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return _response(request, {"id": "created-id"}, status=201)
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        card = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:source-uid\r\nFN:Jane\r\nEND:VCARD\r\n"
        ref = destination.put(destination.collections[0], "source-uid.vcf", card)
        assert ref == "created-id"
        post = next(request for request in requests if request.method == "POST")
        body = json.loads(post.content)
        assert body["singleValueExtendedProperties"] == [{"id": UID_PROPERTY_ID, "value": "source-uid"}]
        assert body["displayName"] == "Jane"
        assert body["birthday"] is None
        assert all(
            body[field] != ""
            for field in (
                "emailAddresses",
                "businessPhones",
                "homePhones",
                "businessAddress",
                "homeAddress",
                "otherAddress",
                "birthday",
                "categories",
                "imAddresses",
            )
        )
    finally:
        destination.close()


def test_graph_destination_update_clears_missing_fields_and_handles_404():
    requests = []
    statuses = iter((204, 404, 412))

    def handler(request):
        requests.append(request)
        if request.method == "PATCH":
            return _response(request, {}, status=next(statuses))
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        card = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:source-uid\r\nFN:Jane\r\nEND:VCARD\r\n"
        assert destination.update(destination.collections[0], "graph-id", 'W/"abc"', card) is True
        assert destination.update(destination.collections[0], "graph-id", 'W/"abc"', card) is False
        assert destination.update(destination.collections[0], "graph-id", 'W/"abc"', card) is False
        patch = next(request for request in requests if request.method == "PATCH")
        body = json.loads(patch.content)
        assert "singleValueExtendedProperties" not in body
        assert body["emailAddresses"] == []
        assert body["businessPhones"] == []
        assert body["homePhones"] == []
        assert body["imAddresses"] == []
        assert body["categories"] == []
        assert body["mobilePhone"] == ""
        assert body["businessAddress"] == {
            "street": "",
            "city": "",
            "state": "",
            "postalCode": "",
            "countryOrRegion": "",
        }
        assert patch.headers["If-Match"] == 'W/"abc"'
        assert patch.url.path == "/v1.0/me/contacts/graph-id"
    finally:
        destination.close()


def test_graph_destination_updates_use_odata_etag_and_omit_if_match_when_missing():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "PATCH":
            return _response(request, {}, status=204)
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if request.url.path == "/v1.0/me/contacts":
            return _response(
                request,
                {
                    "value": [
                        {"id": "with-etag", "displayName": "First", "@odata.etag": 'W/"abc"'},
                        {"id": "without-etag", "displayName": "Second"},
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        collection = destination.collections[0]
        items = destination.items(collection)
        assert [item.etag for item in items] == ['W/"abc"', None]
        card = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:source-uid\r\nFN:Changed\r\nEND:VCARD\r\n"
        for item in items:
            assert destination.update(collection, item.ref, item.etag, card) is True

        patches = [request for request in requests if request.method == "PATCH"]
        assert patches[0].headers["If-Match"] == 'W/"abc"'
        assert "If-Match" not in patches[1].headers
    finally:
        destination.close()


def test_graph_destination_delete_returns_false_on_404():
    def handler(request):
        if request.method == "DELETE":
            return _response(request, {"error": {"message": "missing"}}, status=404)
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        assert destination.delete("graph-id", None) is False
    finally:
        destination.close()


def test_graph_destination_get_returns_etag_and_vcard_bytes():
    def handler(request):
        if request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if request.url.path == "/v1.0/me/contacts/graph-id":
            return _response(
                request,
                {
                    "id": "graph-id",
                    "changeKey": "change-1",
                    "@odata.etag": 'W/"abc"',
                    "displayName": "Imported",
                    "singleValueExtendedProperties": [
                        {"id": UID_PROPERTY_ID, "value": "abc\\,def"}
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        etag, data = destination.get("graph-id")
        assert etag == 'W/"abc"'
        assert isinstance(data, bytes)
        assert vcard_info(data.decode())[0] == "abc\\,def"
    finally:
        destination.close()


def test_graph_contacts_destination_options_and_calendar_rejection():
    config = JobConfig(
        "contacts",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("file", files=["contacts.vcf"]),
                "dest": Endpoint("graph", account_id=4),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    assert config.validate() == []
    assert config.two_way_kinds() == []

    no_account = JobConfig(
        "contacts",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("file", files=["contacts.vcf"]),
                "dest": Endpoint("graph"),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    assert any("saved Microsoft 365 / Outlook account" in error for error in no_account.validate())

    graph_calendar = JobConfig(
        "calendar",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {"source": None, "dest": None},
            "calendars": {
                "source": Endpoint("file", files=["calendar.ics"]),
                "dest": Endpoint("graph", account_id=4),
            },
        },
        Options(),
    )
    assert "Microsoft 365 / Outlook as a calendar destination isn't supported yet." in (
        graph_calendar.validate()
    )


def test_file_source_graph_destination_creates_resumes_and_patches(tmp_path, monkeypatch):
    state = {"contacts": {}, "created": 0, "patches": []}

    class InMemoryGraph:
        def __init__(self, _endpoint, transport=None):
            pass

        def get(self, _path, params=None):
            return {"value": []}

        def iter_values(self, path, _params=None):
            if path.endswith("/contacts"):
                yield from (dict(contact) for contact in state["contacts"].values())

        def post(self, path, body):
            assert path == "/me/contacts"
            state["created"] += 1
            ref = f"graph-{state['created']}"
            state["contacts"][ref] = {
                **body,
                "id": ref,
                "changeKey": f"change-{state['created']}",
            }
            return {"id": ref}

        def patch(self, path, body, headers=None):
            ref = path.rsplit("/", 1)[-1]
            state["contacts"][ref].update(body)
            state["contacts"][ref]["changeKey"] = f"change-{len(state['patches']) + 2}"
            state["patches"].append((ref, body, headers))
            return {}

        def close(self):
            return None

    monkeypatch.setattr("emailsync.dav.graph_dest.GraphClient", InMemoryGraph)
    source_file = tmp_path / "Contacts.vcf"
    source_file.write_text(
        "BEGIN:VCARD\nVERSION:3.0\nUID:abc\\,def\nFN:Before\nEMAIL:before@example.test\nEND:VCARD\n"
    )
    config = JobConfig(
        "File to Graph",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint("file", files=[str(source_file)]),
                "dest": Endpoint("graph"),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )
    store = Store(tmp_path / "graph-pipeline.db")
    job_id = store.create_job("File to Graph", {}, None)

    def run():
        return DavMigration(store, job_id, "contacts", config, RunControl()).run()

    assert run().status == "completed"
    assert state["created"] == 1
    assert state["patches"] == []

    assert run().status == "completed"
    assert state["created"] == 1
    assert state["patches"] == []

    source_file.write_text(
        "BEGIN:VCARD\nVERSION:3.0\nUID:abc\\,def\nFN:After\nEMAIL:after@example.test\nEND:VCARD\n"
    )
    assert run().status == "completed"
    assert state["created"] == 1
    assert len(state["patches"]) == 1
    assert state["contacts"]["graph-1"]["displayName"] == "After"
