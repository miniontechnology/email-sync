import base64
import json
from io import BytesIO
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image

from emailsync.connectors.graph import (
    GraphBadRequestError,
    GraphClient,
    GraphPreconditionFailedError,
)
from emailsync.dav.graph_convert import (
    UID_PROPERTY_ID,
    contact_to_vcard,
    event_to_ics,
    ics_to_graph_event,
    vcard_photo,
    vcard_to_graph_contact,
)
from emailsync.dav.graph_dest import (
    PENDING_PROPERTY_ID,
    GraphCalendarsDestination,
    GraphContactsDestination,
)
from emailsync.dav.graph_source import EVENT_FIELDS
from emailsync.dav.pipeline import DavMigration
from emailsync.dav.source import _decode_objects
from emailsync.dav.vobjects import vcard_info
from emailsync.db import Store
from emailsync.errors import PermanentError, TransientError
from emailsync.jobs.control import RunControl
from emailsync.jobs.retry import retry_call
from emailsync.options import Endpoint, JobConfig, Options


class TokenStub:
    def token(self):
        return "graph-token"


def _image_bytes(format, mode, color):
    output = BytesIO()
    Image.new(mode, (2, 2), color).save(output, format=format)
    return output.getvalue()


class NoWaitControl:
    stopped = False
    aborted = False

    def __init__(self):
        self.throttles = []

    def wait_throttle(self, _on_wait=None):
        return False

    def throttle(self, seconds, reason=None):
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


def _calendar_destination(handler, act_as=""):
    return GraphCalendarsDestination(
        _endpoint(act_as),
        transport=httpx.MockTransport(handler),
    )


def _event_block(uid, *lines):
    return "\r\n".join(("BEGIN:VEVENT", f"UID:{uid}", *lines, "END:VEVENT"))


def _calendar_ics(*events):
    return "\r\n".join(("BEGIN:VCALENDAR", "VERSION:2.0", *events, "END:VCALENDAR", "")).encode()


def _replacement_ics(summary="Recreated"):
    return _calendar_ics(
        _event_block(
            "source-uid",
            "DTSTART:20240701T160000Z",
            "DTEND:20240701T170000Z",
            f"SUMMARY:{summary}",
        )
    )


def _event_with_attachment(content, name="agenda.txt", content_type="text/plain", uid="source-uid"):
    event = {
        "iCalUId": uid,
        "subject": "Meeting",
        "body": {"content": "Agenda"},
        "start": {"dateTime": "2024-07-01T16:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2024-07-01T17:00:00", "timeZone": "UTC"},
        "originalStartTimeZone": "UTC",
        "originalEndTimeZone": "UTC",
        "isAllDay": False,
    }
    return event_to_ics(event, attachments=[(name, content_type, content)])


def _graph_event(
    ref="event-1",
    uid="source-uid",
    pending="0",
    event_type="singleInstance",
    etag='W/"event"',
):
    return {
        "id": ref,
        "iCalUId": uid,
        "@odata.etag": etag,
        "subject": "Meeting",
        "body": {"contentType": "text", "content": "Agenda"},
        "start": {"dateTime": "2024-07-01T16:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2024-07-01T17:00:00", "timeZone": "UTC"},
        "isAllDay": False,
        "location": {"displayName": ""},
        "type": event_type,
        "showAs": "busy",
        "sensitivity": "normal",
        "categories": [],
        "isReminderOn": False,
        "reminderMinutesBeforeStart": 0,
        "singleValueExtendedProperties": [
            {"id": UID_PROPERTY_ID, "value": uid},
            {"id": PENDING_PROPERTY_ID, "value": pending},
        ],
    }


class MemoryCalendarServer:
    def __init__(self):
        self.events = {
            "old": _graph_event(ref="old", uid="source-uid", event_type="seriesMaster"),
        }
        self.requests = []
        self.delete_mode = "success"
        self.promotion_failures_remaining = 0
        self.fail_existence_check = False
        self.next_ref = 0

    def destination(self):
        return _calendar_destination(self).connect()

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "GET" and path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": list(self.events.values())})
        if request.method == "GET" and path.startswith("/v1.0/me/events/"):
            ref = path.rsplit("/", 1)[-1]
            if parse_qs(request.url.query.decode()).get("$select") == ["id"]:
                if self.fail_existence_check:
                    return _response(request, {"error": {"message": "lookup failed"}}, status=500)
                if ref not in self.events:
                    return _response(request, {"error": {"message": "missing"}}, status=404)
                return _response(request, {"id": ref})
        if request.method == "POST" and path == "/v1.0/me/calendars/calendar-1/events":
            body = json.loads(request.content)
            self.next_ref += 1
            ref = f"new-{self.next_ref}"
            properties = {
                prop["id"]: prop.get("value") for prop in body.get("singleValueExtendedProperties", [])
            }
            event = _graph_event(
                ref=ref,
                uid=properties.get(UID_PROPERTY_ID, ""),
                pending=properties.get(PENDING_PROPERTY_ID, "0"),
                event_type="seriesMaster" if body.get("recurrence") else "singleInstance",
                etag=f'W/"{ref}"',
            )
            for field in ("subject", "body", "start", "end", "isAllDay", "location", "showAs", "categories"):
                if field in body:
                    event[field] = body[field]
            self.events[ref] = event
            return _response(request, {"id": ref}, status=201)
        if path.startswith("/v1.0/me/events/"):
            ref = path.rsplit("/", 1)[-1]
            if request.method == "PATCH":
                event = self.events.get(ref)
                if event is None:
                    return _response(request, {"error": {"message": "missing"}}, status=404)
                body = json.loads(request.content)
                properties = body.get("singleValueExtendedProperties") or []
                if (
                    any(
                        prop.get("id") == PENDING_PROPERTY_ID and prop.get("value") == "0"
                        for prop in properties
                    )
                    and self.promotion_failures_remaining > 0
                ):
                    self.promotion_failures_remaining -= 1
                    return _response(request, {"error": {"message": "promotion timed out"}}, status=500)
                for prop in properties:
                    existing = next(
                        (
                            item
                            for item in event["singleValueExtendedProperties"]
                            if item.get("id") == prop.get("id")
                        ),
                        None,
                    )
                    if existing is None:
                        event["singleValueExtendedProperties"].append(prop)
                    else:
                        existing["value"] = prop.get("value")
                return _response(request, {}, status=204)
            if request.method == "DELETE":
                if ref not in self.events:
                    return _response(request, {"error": {"message": "missing"}}, status=404)
                if ref == "old" and self.delete_mode == "fail_keep":
                    return _response(request, {"error": {"message": "delete timed out"}}, status=500)
                self.events.pop(ref)
                if ref == "old" and self.delete_mode == "delete_then_fail":
                    return _response(request, {"error": {"message": "delete timed out"}}, status=500)
                return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")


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


def test_vcard_photo_decodes_v3_and_v4_and_ignores_uris(caplog):
    assert vcard_photo(b"BEGIN:VCARD\nVERSION:3.0\nPHOTO;ENCODING=b;TYPE=GIF,ZIPPED:Z2lm\nEND:VCARD\n") == (
        b"gif",
        "image/gif",
    )
    assert vcard_photo(b"BEGIN:VCARD\nVERSION:4.0\nPHOTO:data:image/png;base64,cG5n\nEND:VCARD\n") == (
        b"png",
        "image/png",
    )
    assert vcard_photo(b"BEGIN:VCARD\nVERSION:4.0\nPHOTO:https://example.test/photo.jpg\nEND:VCARD\n") is None
    with caplog.at_level("WARNING"):
        assert (
            vcard_photo(b"BEGIN:VCARD\nVERSION:3.0\nPHOTO;ENCODING=BASE64;TYPE=JPEG:invalid!\nEND:VCARD\n")
            is None
        )
    assert "undecodable vCard PHOTO" in caplog.text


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


def test_graph_contacts_destination_listing_and_readback_skip_photo_downloads():
    requests = []
    contact = {
        "id": "contact-1",
        "displayName": "One",
        "singleValueExtendedProperties": [{"id": UID_PROPERTY_ID, "value": "source-uid"}],
    }

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/contactFolders":
            return _response(request, {"value": []})
        if request.method == "GET" and path == "/v1.0/me/contacts":
            return _response(request, {"value": [contact]})
        if request.method == "GET" and path == "/v1.0/me/contacts/contact-1":
            return _response(request, contact)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        [item] = destination.items(destination.collections[0])
        assert item.uid == "source-uid"
        assert b"PHOTO" not in item.data
        _, data = destination.get("contact-1")
        assert b"PHOTO" not in data
        assert not any("/photo" in request.url.path for request in requests)
    finally:
        destination.close()


def test_graph_contact_photo_uploads_vcard3_and_vcard4_after_create_and_update():
    uploads = []

    def handler(request):
        if request.method == "GET" and request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if request.method == "POST" and request.url.path.endswith("/contacts"):
            return _response(request, {"id": "created"})
        if request.method == "PATCH" and request.url.path.endswith("/contacts/updated"):
            return _response(request, {}, status=204)
        if request.method == "PUT" and request.url.path.endswith("/photo/$value"):
            uploads.append((request.url.path, request.content, request.headers["Content-Type"]))
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        jpeg = _image_bytes("JPEG", "RGB", (24, 48, 72))
        transparent_png = _image_bytes("PNG", "RGBA", (200, 0, 0, 0))
        v3 = (
            b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:one\r\nFN:One\r\n"
            + b"PHOTO;ENCODING=b;TYPE=JPEG:"
            + base64.b64encode(jpeg)
            + b"\r\nEND:VCARD\r\n"
        )
        v4 = (
            b"BEGIN:VCARD\nVERSION:4.0\nUID:two\nFN:Two\nPHOTO:data:image/png;base64,"
            + base64.b64encode(transparent_png)
            + b"\nEND:VCARD\n"
        )

        assert destination.put(destination.collections[0], "one.vcf", v3) == "created"
        assert destination.update(destination.collections[0], "updated", None, v4) is True
        assert [upload[0] for upload in uploads] == [
            "/v1.0/me/contacts/created/photo/$value",
            "/v1.0/me/contacts/updated/photo/$value",
        ]
        assert uploads[0][1:] == (jpeg, "image/jpeg")
        assert uploads[1][2] == "image/jpeg"
        with Image.open(BytesIO(uploads[1][1])) as image:
            assert image.format == "JPEG"
            assert image.convert("RGB").getpixel((0, 0)) == (255, 255, 255)
    finally:
        destination.close()


def test_graph_contact_photo_uri_is_not_uploaded():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "GET" and request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if request.method == "POST":
            return _response(request, {"id": "created"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        data = b"BEGIN:VCARD\nVERSION:4.0\nUID:one\nFN:One\nPHOTO:https://example.test/photo.jpg\nEND:VCARD\n"
        assert destination.put(destination.collections[0], "one.vcf", data) == "created"
        assert not any(request.method == "PUT" for request in requests)
    finally:
        destination.close()


def test_graph_contact_photo_failures_and_oversize_are_nonfatal(monkeypatch, caplog):
    photo_puts = 0

    def handler(request):
        nonlocal photo_puts
        if request.method == "GET" and request.url.path.endswith("/contactFolders"):
            return _response(request, {"value": []})
        if request.method == "POST":
            return _response(request, {"id": "created"})
        if request.method == "PUT":
            photo_puts += 1
            return _response(request, {"error": {"message": "Photo refused"}}, status=503)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        valid_png = _image_bytes("PNG", "RGBA", (0, 0, 0, 128))
        photo = (
            b"BEGIN:VCARD\nVERSION:3.0\nUID:one\nFN:One\nPHOTO;ENCODING=BASE64;TYPE=PNG:"
            + base64.b64encode(valid_png)
            + b"\nEND:VCARD\n"
        )
        with caplog.at_level("WARNING"):
            assert destination.put(destination.collections[0], "one.vcf", photo) == "created"
        assert "photo upload failed" in caplog.text
        assert photo_puts == 1

        invalid_photo = (
            b"BEGIN:VCARD\nVERSION:3.0\nUID:invalid\nFN:Invalid\nPHOTO;ENCODING=BASE64;TYPE=PNG:"
            + base64.b64encode(b"not an image")
            + b"\nEND:VCARD\n"
        )
        with caplog.at_level("WARNING"):
            assert destination.put(destination.collections[0], "invalid.vcf", invalid_photo) == "created"
        assert "could not be converted to JPEG" in caplog.text
        assert photo_puts == 1

        monkeypatch.setattr(
            "emailsync.dav.graph_dest.vcard_photo",
            lambda _data: (b"x" * (4 * 1024 * 1024 + 1), "image/jpeg"),
        )
        with caplog.at_level("WARNING"):
            assert (
                destination.put(
                    destination.collections[0],
                    "two.vcf",
                    b"BEGIN:VCARD\nVERSION:3.0\nUID:two\nFN:Two\nEND:VCARD\n",
                )
                == "created"
            )
        assert "over 4 MB" in caplog.text
        assert photo_puts == 1
    finally:
        destination.close()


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


@pytest.mark.parametrize("failure", ("server", "timeout", "missing_retry_after", "invalid_retry_after"))
def test_graph_post_does_not_retry_uncertain_outcomes(failure):
    requests = []

    def handler(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("response timed out", request=request)
        status = 503 if failure.endswith("_retry_after") else 500
        headers = {"Retry-After": "soon"} if failure == "invalid_retry_after" else None
        return _response(request, {"error": {"message": "failed"}}, status=status, headers=headers)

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
        assert (
            next(collection for collection in destination.collections if collection["id"] == "contacts-id")[
                "displayname"
            ]
            == "Contacts (2)"
        )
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
        if path.endswith("/photo/$value"):
            return _response(request, {"error": {"message": "missing"}}, status=404)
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
                            "singleValueExtendedProperties": [{"id": UID_PROPERTY_ID, "value": "abc\\,def"}],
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
        if path.endswith("/photo/$value"):
            return _response(request, {"error": {"message": "missing"}}, status=404)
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
        if request.method == "GET" and request.url.path.endswith("/photo/$value"):
            return _response(request, {"error": {"message": "missing"}}, status=404)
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
                    "singleValueExtendedProperties": [{"id": UID_PROPERTY_ID, "value": "abc\\,def"}],
                },
            )
        if request.url.path.endswith("/photo/$value"):
            return _response(request, {"error": {"message": "missing"}}, status=404)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _destination(handler).connect()
    try:
        etag, data = destination.get("graph-id")
        assert etag == 'W/"abc"'
        assert isinstance(data, bytes)
        assert vcard_info(data.decode())[0] == "abc\\,def"
    finally:
        destination.close()


def test_graph_calendar_destination_discovers_and_creates_flat_collections():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars" and request.method == "GET":
            return _response(
                request,
                {
                    "value": [
                        {"id": "calendar-2", "name": "Work"},
                        {"id": "calendar-1", "name": "Personal"},
                        {"id": "calendar-4", "name": "Personal"},
                    ]
                },
            )
        if request.url.path == "/v1.0/me/calendars" and request.method == "POST":
            assert json.loads(request.content) == {"name": "Imported"}
            return _response(request, {"id": "calendar-3", "name": "Imported"}, status=201)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        assert destination.direct is False
        collections = {item["displayname"]: item for item in destination.collections}
        assert collections["Personal"]["href"] == "/me/calendars/calendar-1/events"
        assert collections["Personal (2)"]["href"] == "/me/calendars/calendar-4/events"
        assert collections["Work"]["id"] == "calendar-2"
        assert destination.create_collection("Work") is collections["Work"]
        assert destination.create_collection("Personal (2)") is collections["Personal (2)"]
        created = destination.create_collection("Imported")
        assert created == {
            "href": "/me/calendars/calendar-3/events",
            "id": "calendar-3",
            "name": "Imported",
            "displayname": "Imported",
        }
        assert [request.method for request in requests].count("POST") == 1
    finally:
        destination.close()


def test_graph_calendar_destination_uses_act_as_user_path():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/users/shared@example.test/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Shared"}]})
        if request.url.path == "/v1.0/users/shared@example.test/calendars/calendar-1/events":
            return _response(request, {"value": []})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler, act_as="shared@example.test").connect()
    try:
        collection = destination.collections[0]
        assert collection["href"] == "/users/shared@example.test/calendars/calendar-1/events"
        destination.items(collection)
        assert all("/v1.0/me/" not in request.url.path for request in requests)
    finally:
        destination.close()


def test_graph_calendar_destination_lists_events_and_hides_pending_series():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/calendars/calendar-1/events":
            return _response(
                request,
                {
                    "value": [
                        _graph_event(ref="single", uid="source-uid", etag='W/"single"'),
                        _graph_event(
                            ref="pending-series",
                            uid="pending-uid",
                            pending="1",
                            event_type="seriesMaster",
                        ),
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        items = destination.items(collection)
        assert len(items) == 1
        assert items[0].uid == "source-uid"
        assert items[0].ref == "single"
        assert items[0].etag == 'W/"single"'
        assert b"UID:source-uid" in items[0].data
        assert destination._event_types["single"] == "singleInstance"
        assert destination._pending == {"pending-uid": ["pending-series"]}
        assert not any(
            request.method == "GET" and request.url.path == "/v1.0/me/events/single" for request in requests
        )

        request = next(item for item in requests if item.url.path.endswith("/events"))
        query = parse_qs(request.url.query.decode())
        assert query["$top"] == ["100"]
        assert query["$select"] == [EVENT_FIELDS]
        assert UID_PROPERTY_ID in query["$expand"][0]
        assert PENDING_PROPERTY_ID in query["$expand"][0]
        assert request.headers["Prefer"] == 'outlook.body-content-type="text", outlook.timezone="UTC"'
    finally:
        destination.close()


def test_graph_calendar_destination_falls_back_without_expansion_once(caplog):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/events/graph-id":
            return _response(
                request,
                _graph_event(ref="graph-id", uid="stored-source-uid"),
            )
        if request.url.path.endswith("/events"):
            if "$expand" in parse_qs(request.url.query.decode()):
                return _response(request, {"error": {"message": "expand unsupported"}}, status=400)
            return _response(request, {"value": [_graph_event(ref="graph-id", uid="ignored")]})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        with caplog.at_level("WARNING"):
            first = destination.items(destination.collections[0])
            second = destination.items(destination.collections[0])
        assert [item.uid for item in first] == [item.uid for item in second] == ["stored-source-uid"]
        assert (
            sum("calendar event UID and pending marker expansion" in r.message for r in caplog.records) == 1
        )
        event_requests = [request for request in requests if request.url.path.endswith("/events")]
        assert sum("$expand" in parse_qs(request.url.query.decode()) for request in event_requests) == 1
        assert sum("$expand" not in parse_qs(request.url.query.decode()) for request in event_requests) == 2
        _etag, data = destination.get("graph-id")
        assert list(_decode_objects(data, "calendars"))[0].uid == "stored-source-uid"
    finally:
        destination.close()


def test_graph_calendar_fallback_checks_pending_marker_for_series_master():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path.endswith("/calendar-1/events"):
            if "$expand" in parse_qs(request.url.query.decode()):
                return _response(request, {"error": {"message": "list expand unsupported"}}, status=400)
            return _response(
                request,
                {"value": [_graph_event(ref="pending-series", event_type="seriesMaster")]},
            )
        if request.url.path.endswith("/events/pending-series"):
            return _response(
                request,
                {
                    "singleValueExtendedProperties": [
                        {"id": UID_PROPERTY_ID, "value": "pending-uid"},
                        {"id": PENDING_PROPERTY_ID, "value": "1"},
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        assert destination.items(destination.collections[0]) == []
        assert destination._pending == {"pending-uid": ["pending-series"]}
        details_request = next(
            request for request in requests if request.url.path.endswith("/events/pending-series")
        )
        assert "$expand" in parse_qs(details_request.url.query.decode())
    finally:
        destination.close()


def test_graph_calendar_fallback_resolves_pending_replacements_for_single_events():
    requests = []
    events = {
        "old": {
            "id": "old",
            "type": "singleInstance",
            "subject": "Old",
            "start": {"dateTime": "2024-01-01T09:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2024-01-01T10:00:00", "timeZone": "UTC"},
            "singleValueExtendedProperties": [
                {"id": UID_PROPERTY_ID, "value": "source-uid"},
                {"id": PENDING_PROPERTY_ID, "value": "0"},
            ],
        },
        "new": {
            "id": "new",
            "type": "singleInstance",
            "subject": "New",
            "start": {"dateTime": "2024-01-01T09:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2024-01-01T10:00:00", "timeZone": "UTC"},
            "singleValueExtendedProperties": [
                {"id": UID_PROPERTY_ID, "value": "source-uid"},
                {"id": PENDING_PROPERTY_ID, "value": "2"},
            ],
        },
    }

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path.endswith("/calendar-1/events"):
            if "$expand" in parse_qs(request.url.query.decode()):
                return _response(request, {"error": {"message": "list expand unsupported"}}, status=400)
            return _response(
                request,
                {
                    "value": [
                        {
                            "id": event["id"],
                            "type": event["type"],
                            "subject": event["subject"],
                            "start": event["start"],
                            "end": event["end"],
                        }
                        for event in events.values()
                    ]
                },
            )
        if path in ("/v1.0/me/events/old", "/v1.0/me/events/new"):
            return _response(request, events[path.rsplit("/", 1)[-1]])
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        visible = destination.items(destination.collections[0])
        assert [item.ref for item in visible] == ["old"]
        assert destination._pending == {"source-uid": ["new"]}
        details = [
            request
            for request in requests
            if request.url.path in ("/v1.0/me/events/old", "/v1.0/me/events/new")
        ]
        assert len(details) == 2
        assert all("$expand" in parse_qs(request.url.query.decode()) for request in details)
    finally:
        destination.close()


def test_graph_calendar_fallback_fails_safely_when_pending_marker_cannot_be_read():
    def handler(request):
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path.endswith("/calendar-1/events"):
            if "$expand" in parse_qs(request.url.query.decode()):
                return _response(request, {"error": {"message": "list expand unsupported"}}, status=400)
            return _response(
                request,
                {"value": [_graph_event(ref="series", event_type="seriesMaster")]},
            )
        if request.url.path.endswith("/events/series"):
            return _response(request, {"error": {"message": "detail expand unsupported"}}, status=400)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        with pytest.raises(PermanentError, match="safely resume a calendar event"):
            destination.items(destination.collections[0])
    finally:
        destination.close()


def test_graph_calendar_destination_puts_single_event_without_attendees():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1.0/me/calendars" and request.method == "GET":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/calendars/calendar-1/events" and request.method == "POST":
            return _response(request, {"id": "created-event"}, status=201)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        data = _calendar_ics(
            _event_block(
                "source-uid",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "SUMMARY:Planning",
            )
        )
        ref = destination.put(destination.collections[0], "source-uid.ics", data)

        assert ref == "created-event"
        post = next(request for request in requests if request.method == "POST")
        body = json.loads(post.content)
        assert body["subject"] == "Planning"
        assert body["singleValueExtendedProperties"] == [{"id": UID_PROPERTY_ID, "value": "source-uid"}]
        assert "attendees" not in body
        assert body["isReminderOn"] is False
    finally:
        destination.close()


def test_graph_calendar_destination_creates_pending_series_and_applies_instances():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events" and request.method == "POST":
            return _response(request, {"id": "series-1"}, status=201)
        if path == "/v1.0/me/events/series-1/instances":
            return _response(
                request,
                {
                    "value": [
                        {"id": "instance-2", "originalStart": "2024-07-02T13:00:00Z"},
                        {"id": "instance-3", "originalStart": "2024-07-03T13:00:00Z"},
                    ]
                },
            )
        if request.method in ("DELETE", "PATCH"):
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        data = _calendar_ics(
            _event_block(
                "series-uid",
                "DTSTART;TZID=America/New_York:20240701T090000",
                "DTEND;TZID=America/New_York:20240701T100000",
                "RRULE:FREQ=DAILY;COUNT=3",
                "EXDATE;TZID=America/New_York:20240703T090000",
                "SUMMARY:Series",
            ),
            _event_block(
                "series-uid",
                "RECURRENCE-ID;TZID=America/New_York:20240702T090000",
                "DTSTART;TZID=America/New_York:20240702T110000",
                "DTEND;TZID=America/New_York:20240702T120000",
                "SUMMARY:Changed occurrence",
                "DESCRIPTION:New time",
            ),
        )

        assert destination.put(destination.collections[0], "series-uid.ics", data) == "series-1"
        post = next(request for request in requests if request.method == "POST")
        post_body = json.loads(post.content)
        assert post_body["singleValueExtendedProperties"] == [
            {"id": UID_PROPERTY_ID, "value": "series-uid"},
            {"id": PENDING_PROPERTY_ID, "value": "1"},
        ]
        assert "attendees" not in post_body

        instance_queries = [
            request for request in requests if request.url.path.endswith("/series-1/instances")
        ]
        assert len(instance_queries) == 2
        for request in instance_queries:
            query = parse_qs(request.url.query.decode())
            assert query["$select"] == ["id,originalStart,start"]
            assert request.headers["Prefer"] == 'outlook.timezone="UTC"'
        assert (
            sum(
                request.method == "DELETE" and request.url.path.endswith("/instance-3")
                for request in requests
            )
            == 1
        )
        override_patch = next(
            request
            for request in requests
            if request.method == "PATCH" and request.url.path.endswith("/instance-2")
        )
        patch = json.loads(override_patch.content)
        assert patch["subject"] == "Changed occurrence"
        assert patch["start"] == {
            "dateTime": "2024-07-02T11:00:00",
            "timeZone": "Eastern Standard Time",
        }
        assert "attendees" not in patch
        assert "recurrence" not in patch

        final_patch = next(
            request
            for request in requests
            if request.method == "PATCH" and request.url.path.endswith("/series-1")
        )
        assert json.loads(final_patch.content) == {
            "singleValueExtendedProperties": [{"id": PENDING_PROPERTY_ID, "value": "0"}]
        }
    finally:
        destination.close()


def test_graph_calendar_destination_cleans_up_series_when_exception_patch_fails():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events" and request.method == "POST":
            return _response(request, {"id": "series-1"}, status=201)
        if path.endswith("/series-1/instances"):
            return _response(
                request,
                {"value": [{"id": "instance-2", "originalStart": "2024-07-02T13:00:00Z"}]},
            )
        if request.method == "PATCH":
            return _response(request, {"error": {"message": "patch failed"}}, status=400)
        if request.method == "DELETE":
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        data = _calendar_ics(
            _event_block(
                "series-uid",
                "DTSTART;TZID=America/New_York:20240701T090000",
                "DTEND;TZID=America/New_York:20240701T100000",
                "RRULE:FREQ=DAILY;COUNT=3",
                "SUMMARY:Series",
            ),
            _event_block(
                "series-uid",
                "RECURRENCE-ID;TZID=America/New_York:20240702T090000",
                "DTSTART;TZID=America/New_York:20240702T110000",
                "DTEND;TZID=America/New_York:20240702T120000",
                "SUMMARY:Changed occurrence",
            ),
        )

        with pytest.raises(GraphBadRequestError, match="patch failed"):
            destination.put(destination.collections[0], "series-uid.ics", data)

        assert any(
            request.method == "DELETE" and request.url.path.endswith("/series-1") for request in requests
        )
    finally:
        destination.close()


def test_graph_calendar_destination_matches_all_day_exdates_by_date():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events" and request.method == "POST":
            return _response(request, {"id": "series-1"}, status=201)
        if path.endswith("/series-1/instances"):
            return _response(
                request,
                {"value": [{"id": "instance-2", "originalStart": "2024-07-02T00:00:00Z"}]},
            )
        if request.method in ("DELETE", "PATCH"):
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        data = _calendar_ics(
            _event_block(
                "all-day-uid",
                "DTSTART;VALUE=DATE:20240701",
                "DTEND;VALUE=DATE:20240702",
                "RRULE:FREQ=DAILY;COUNT=2",
                "EXDATE;VALUE=DATE:20240702",
                "SUMMARY:All day",
            )
        )
        destination.put(destination.collections[0], "all-day-uid.ics", data)

        query_request = next(request for request in requests if request.url.path.endswith("/instances"))
        query = parse_qs(query_request.url.query.decode())
        assert query["startDateTime"] == ["2024-07-01T00:00:00Z"]
        assert query["endDateTime"] == ["2024-07-03T00:00:00Z"]
        assert any(
            request.method == "DELETE" and request.url.path.endswith("/instance-2") for request in requests
        )
    finally:
        destination.close()


@pytest.mark.parametrize("pending_delete_status", (204, 404))
def test_graph_calendar_destination_hides_and_cleans_pending_events_on_next_put(
    pending_delete_status,
):
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path == "/v1.0/me/calendars/calendar-1/events" and request.method == "GET":
            return _response(
                request,
                {
                    "value": [
                        _graph_event(
                            ref="pending-series",
                            uid="retry-uid",
                            pending="1",
                            event_type="seriesMaster",
                        )
                    ]
                },
            )
        if path == "/v1.0/me/events/pending-series" and request.method == "DELETE":
            body = {} if pending_delete_status == 204 else {"error": {"message": "already removed"}}
            return _response(request, body, status=pending_delete_status)
        if path == "/v1.0/me/calendars/calendar-1/events" and request.method == "POST":
            return _response(request, {"id": "new-event"}, status=201)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        assert destination.items(collection) == []
        assert destination._pending == {"retry-uid": ["pending-series"]}
        data = _calendar_ics(
            _event_block(
                "retry-uid",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "SUMMARY:Retry",
            )
        )
        assert destination.put(collection, "retry-uid.ics", data) == "new-event"
        assert destination._pending == {}
        relevant = [
            (request.method, request.url.path) for request in requests if request.method in ("DELETE", "POST")
        ]
        assert relevant == [
            ("DELETE", "/v1.0/me/events/pending-series"),
            ("POST", "/v1.0/me/calendars/calendar-1/events"),
        ]
    finally:
        destination.close()


def test_graph_calendar_single_updates_use_if_match_only_when_etag_exists():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path.endswith("/calendar-1/events"):
            return _response(
                request,
                {
                    "value": [
                        _graph_event(ref="with-etag", uid="uid-1", etag='W/"abc"'),
                        _graph_event(ref="without-etag", uid="uid-2", etag=None),
                    ]
                },
            )
        if request.method == "PATCH":
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        items = destination.items(collection)
        data = _calendar_ics(
            _event_block(
                "uid-1",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "SUMMARY:Updated",
            )
        )
        assert destination.update(collection, items[0].ref, items[0].etag, data) is True
        assert destination.update(collection, items[1].ref, items[1].etag, data) is True
        patches = [request for request in requests if request.method == "PATCH"]
        assert patches[0].headers["If-Match"] == 'W/"abc"'
        assert "If-Match" not in patches[1].headers
        assert patches[0].url.path == "/v1.0/me/events/with-etag"
        patch_body = json.loads(patches[0].content)
        assert patch_body["body"] == {"contentType": "text", "content": ""}
        assert patch_body["categories"] == []
        assert patch_body["location"] == {"displayName": ""}
        assert patch_body["isAllDay"] is False
        assert patch_body["isReminderOn"] is False
        assert "singleValueExtendedProperties" not in patch_body
    finally:
        destination.close()


@pytest.mark.parametrize("status", (404, 412))
def test_graph_calendar_single_update_returns_false_for_missing_or_changed_event(status):
    def handler(request):
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path.endswith("/calendar-1/events"):
            return _response(request, {"value": [_graph_event(ref="event-1")]})
        if request.method == "PATCH":
            return _response(request, {"error": {"message": "conflict"}}, status=status)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        item = destination.items(collection)[0]
        data = _calendar_ics(
            _event_block(
                "source-uid",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "SUMMARY:Updated",
            )
        )
        assert destination.update(collection, item.ref, item.etag, data) is False
    finally:
        destination.close()


def test_graph_calendar_destination_delete_returns_false_on_404():
    def handler(request):
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "DELETE":
            return _response(request, {"error": {"message": "missing"}}, status=404)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        assert destination.delete("missing-event", None) is False
    finally:
        destination.close()


@pytest.mark.parametrize("old_delete_status", (204, 404))
def test_graph_calendar_recurring_update_replaces_then_deletes_old_event(old_delete_status):
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path.endswith("/calendar-1/events") and request.method == "GET":
            return _response(
                request,
                {"value": [_graph_event(ref="old-series", event_type="seriesMaster")]},
            )
        if path.endswith("/calendar-1/events") and request.method == "POST":
            return _response(request, {"id": "new-event"}, status=201)
        if request.method == "PATCH":
            return _response(request, {}, status=204)
        if request.method == "DELETE":
            body = {} if old_delete_status == 204 else {"error": {"message": "old event missing"}}
            return _response(request, body, status=old_delete_status)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        data = _calendar_ics(
            _event_block(
                "source-uid",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "SUMMARY:Recreated",
            )
        )
        assert destination.update(collection, old_item.ref, old_item.etag, data) is True
        operations = [
            (request.method, request.url.path) for request in requests if request.method in ("POST", "DELETE")
        ]
        assert operations == [
            ("POST", "/v1.0/me/calendars/calendar-1/events"),
            ("DELETE", "/v1.0/me/events/old-series"),
        ]
    finally:
        destination.close()


def test_graph_calendar_replace_update_keeps_new_event_if_old_delete_fails():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if path.endswith("/calendar-1/events") and request.method == "GET":
            return _response(
                request,
                {"value": [_graph_event(ref="old-series", event_type="seriesMaster")]},
            )
        if path.endswith("/calendar-1/events") and request.method == "POST":
            return _response(request, {"id": "new-event"}, status=201)
        if request.method == "PATCH":
            return _response(request, {}, status=204)
        if request.method == "DELETE" and path.endswith("/old-series"):
            return _response(request, {"error": {"message": "old delete failed"}}, status=500)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        data = _calendar_ics(
            _event_block(
                "source-uid",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "SUMMARY:Recreated",
            )
        )
        with pytest.raises(TransientError, match="HTTP 500"):
            destination.update(collection, old_item.ref, old_item.etag, data)
        assert not any(
            request.method == "DELETE" and request.url.path.endswith("/new-event") for request in requests
        )
    finally:
        destination.close()


def test_graph_calendar_replace_recovers_after_crash_before_old_delete():
    server = MemoryCalendarServer()
    destination = server.destination()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        client_delete = destination.client.delete

        def crash_before_delete(path):
            if path.endswith("/old"):
                raise RuntimeError("simulated crash")
            return client_delete(path)

        destination.client.delete = crash_before_delete
        with pytest.raises(RuntimeError, match="simulated crash"):
            destination.update(collection, old_item.ref, old_item.etag, _replacement_ics())
        pending_ref = next(ref for ref in server.events if ref != "old")
        assert server.events[pending_ref]["singleValueExtendedProperties"][-1]["value"] == "2"
    finally:
        destination.close()

    destination = server.destination()
    try:
        collection = destination.collections[0]
        visible = destination.items(collection)
        assert [item.ref for item in visible] == ["old"]
        assert destination._pending == {"source-uid": [pending_ref]}

        destination.update(collection, visible[0].ref, visible[0].etag, _replacement_ics("Retried"))
        visible = destination.items(collection)
        assert len(visible) == 1
        assert visible[0].ref != "old"
        assert list(server.events) == [visible[0].ref]
        assert server.events[visible[0].ref]["singleValueExtendedProperties"][-1]["value"] == "0"
    finally:
        destination.close()


def test_graph_calendar_replace_retries_promotion_when_old_copy_is_gone():
    server = MemoryCalendarServer()
    server.promotion_failures_remaining = 2
    destination = server.destination()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        assert destination.update(collection, old_item.ref, old_item.etag, _replacement_ics())
        assert "old" not in server.events
        [pending_ref] = server.events
        assert server.events[pending_ref]["singleValueExtendedProperties"][-1]["value"] == "2"
        assert sum(request.method == "POST" for request in server.requests) == 1
        promotion_attempts = [
            request
            for request in server.requests
            if request.method == "PATCH"
            and any(
                prop.get("id") == PENDING_PROPERTY_ID and prop.get("value") == "0"
                for prop in json.loads(request.content).get("singleValueExtendedProperties", [])
            )
        ]
        assert len(promotion_attempts) == 2
    finally:
        destination.close()

    destination = server.destination()
    try:
        collection = destination.collections[0]
        request_count = len(server.requests)
        visible = destination.items(collection)
        assert [item.ref for item in visible] == [pending_ref]
        assert server.events[pending_ref]["singleValueExtendedProperties"][-1]["value"] == "2"
        assert len(server.events) == 1
        assert not any(
            request.method in ("POST", "PATCH", "DELETE") for request in server.requests[request_count:]
        )
    finally:
        destination.close()


def test_graph_calendar_replace_retries_after_delete_failure_with_old_present():
    server = MemoryCalendarServer()
    server.delete_mode = "fail_keep"
    destination = server.destination()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        with pytest.raises(TransientError, match="HTTP 500"):
            destination.update(collection, old_item.ref, old_item.etag, _replacement_ics())

        first_ref = next(ref for ref in server.events if ref != "old")
        assert destination._pending == {"source-uid": [first_ref]}
        assert server.events[first_ref]["singleValueExtendedProperties"][-1]["value"] == "2"

        server.delete_mode = "success"
        assert destination.update(collection, old_item.ref, old_item.etag, _replacement_ics("Retried"))

        [remaining_ref] = server.events
        assert remaining_ref != first_ref
        assert remaining_ref != "old"
        assert server.events[remaining_ref]["singleValueExtendedProperties"][-1]["value"] == "0"
        assert destination._pending == {}
    finally:
        destination.close()


def test_graph_calendar_replace_keeps_new_copy_when_delete_timed_out_after_old_removal():
    server = MemoryCalendarServer()
    server.delete_mode = "delete_then_fail"
    destination = server.destination()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        assert destination.update(collection, old_item.ref, old_item.etag, _replacement_ics())
        assert "old" not in server.events
        [new_ref] = server.events
        assert server.events[new_ref]["singleValueExtendedProperties"][-1]["value"] == "0"
        assert len(server.events) == 1
    finally:
        destination.close()


def test_graph_calendar_replace_retries_when_delete_failed_and_old_remains():
    server = MemoryCalendarServer()
    server.delete_mode = "fail_keep"
    destination = server.destination()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        with pytest.raises(TransientError, match="HTTP 500"):
            destination.update(collection, old_item.ref, old_item.etag, _replacement_ics())
        pending_ref = next(ref for ref in server.events if ref != "old")
        assert destination._pending == {"source-uid": [pending_ref]}

        server.delete_mode = "success"
        assert destination.update(collection, old_item.ref, old_item.etag, _replacement_ics("Retried"))
        [visible_ref] = server.events
        assert visible_ref not in ("old", pending_ref)
        assert server.events[visible_ref]["singleValueExtendedProperties"][-1]["value"] == "0"
        assert destination._pending == {}
    finally:
        destination.close()


def test_graph_calendar_replace_keeps_both_copies_when_existence_check_fails():
    server = MemoryCalendarServer()
    server.delete_mode = "fail_keep"
    server.fail_existence_check = True
    destination = server.destination()
    try:
        collection = destination.collections[0]
        old_item = destination.items(collection)[0]
        with pytest.raises(TransientError, match="HTTP 500"):
            destination.update(collection, old_item.ref, old_item.etag, _replacement_ics())

        [old_ref, new_ref] = server.events
        assert old_ref == "old"
        assert server.events[new_ref]["singleValueExtendedProperties"][-1]["value"] == "2"
        assert destination._pending == {}
    finally:
        destination.close()


def test_graph_calendar_attachment_create_uploads_while_pending_then_promotes():
    requests = []
    content = bytes(range(256)) * 4

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "POST" and path == "/v1.0/me/calendars/calendar-1/events":
            body = json.loads(request.content)
            properties = {prop["id"]: prop["value"] for prop in body["singleValueExtendedProperties"]}
            assert properties[PENDING_PROPERTY_ID] == "1"
            assert properties[UID_PROPERTY_ID] == "source-uid"
            return _response(request, {"id": "event-1"}, status=201)
        if request.method == "POST" and path == "/v1.0/me/events/event-1/attachments":
            assert json.loads(request.content) == {
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": "agenda.txt",
                "contentType": "text/plain",
                "contentBytes": base64.b64encode(content).decode("ascii"),
            }
            return _response(request, {"id": "attachment-1"}, status=201)
        if request.method == "PATCH" and path == "/v1.0/me/events/event-1":
            body = json.loads(request.content)
            assert body["singleValueExtendedProperties"] == [{"id": PENDING_PROPERTY_ID, "value": "0"}]
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        ref = destination.put(
            destination.collections[0],
            "event.ics",
            _event_with_attachment(content),
        )
        assert ref == "event-1"
        operations = [
            (request.method, request.url.path) for request in requests if request.method in ("POST", "PATCH")
        ]
        assert operations == [
            ("POST", "/v1.0/me/calendars/calendar-1/events"),
            ("POST", "/v1.0/me/events/event-1/attachments"),
            ("PATCH", "/v1.0/me/events/event-1"),
        ]
    finally:
        destination.close()


def test_graph_calendar_attachment_upload_session_sends_two_unauthenticated_chunks():
    requests = []
    content = b"x" * (5 * 1024 * 1024)

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "POST" and path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"id": "event-1"}, status=201)
        if request.method == "POST" and path == "/v1.0/me/events/event-1/attachments/createUploadSession":
            body = json.loads(request.content)
            assert body["AttachmentItem"] == {
                "attachmentType": "file",
                "name": "agenda.txt",
                "size": len(content),
                "contentType": "text/plain",
            }
            return _response(request, {"uploadUrl": "https://upload.example/session"}, status=201)
        if request.url.host == "upload.example":
            return httpx.Response(202, request=request)
        if request.method == "PATCH" and path == "/v1.0/me/events/event-1":
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        destination.put(
            destination.collections[0],
            "event.ics",
            _event_with_attachment(content),
        )
        chunks = [request for request in requests if request.url.host == "upload.example"]
        assert len(chunks) == 2
        assert [request.headers["Content-Range"] for request in chunks] == [
            f"bytes 0-{4 * 1024 * 1024 - 1}/{len(content)}",
            f"bytes {4 * 1024 * 1024}-{len(content) - 1}/{len(content)}",
        ]
        assert [len(request.content) for request in chunks] == [4 * 1024 * 1024, 1024 * 1024]
        assert all("authorization" not in request.headers for request in chunks)
    finally:
        destination.close()


def test_graph_calendar_attachment_failure_rolls_back_created_event():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "POST" and path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"id": "event-1"}, status=201)
        if request.method == "POST" and path == "/v1.0/me/events/event-1/attachments":
            return _response(request, {"error": {"message": "upload failed"}}, status=500)
        if request.method == "DELETE" and path == "/v1.0/me/events/event-1":
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        with pytest.raises(PermanentError, match="POST outcome is unknown"):
            destination.put(
                destination.collections[0],
                "event.ics",
                _event_with_attachment(b"small file"),
            )
        assert any(
            request.method == "DELETE" and request.url.path == "/v1.0/me/events/event-1"
            for request in requests
        )
    finally:
        destination.close()


def test_graph_calendar_uri_attachment_is_preserved_in_body_not_uploaded():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "POST" and path == "/v1.0/me/calendars/calendar-1/events":
            body = json.loads(request.content)
            assert "Attachments:\nhttps://example.test/agenda.ics" in body["body"]["content"]
            return _response(request, {"id": "event-1"}, status=201)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    data = _calendar_ics(
        _event_block(
            "source-uid",
            "DTSTART:20240701T160000Z",
            "DTEND:20240701T170000Z",
            "ATTACH:https://example.test/agenda.ics",
        )
    )
    destination = _calendar_destination(handler).connect()
    try:
        assert destination.put(destination.collections[0], "event.ics", data) == "event-1"
        assert not any("/attachments" in request.url.path for request in requests)
    finally:
        destination.close()


def test_graph_calendar_attachment_update_recreates_before_replacing_old_event():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "GET" and path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": [_graph_event(ref="old-event")]})
        if request.method == "POST" and path == "/v1.0/me/calendars/calendar-1/events":
            body = json.loads(request.content)
            properties = {prop["id"]: prop["value"] for prop in body["singleValueExtendedProperties"]}
            assert properties[PENDING_PROPERTY_ID] == "1"
            return _response(request, {"id": "new-event"}, status=201)
        if request.method == "POST" and path == "/v1.0/me/events/new-event/attachments":
            return _response(request, {"id": "attachment-1"}, status=201)
        if request.method == "PATCH" and path == "/v1.0/me/events/new-event":
            return _response(request, {}, status=204)
        if request.method == "DELETE" and path == "/v1.0/me/events/old-event":
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        collection = destination.collections[0]
        [old_item] = destination.items(collection)
        assert destination.update(
            collection,
            old_item.ref,
            old_item.etag,
            _event_with_attachment(b"replacement"),
        )
        operations = [
            (request.method, request.url.path)
            for request in requests
            if request.method in ("POST", "PATCH", "DELETE")
        ]
        assert operations == [
            ("POST", "/v1.0/me/calendars/calendar-1/events"),
            ("POST", "/v1.0/me/events/new-event/attachments"),
            ("PATCH", "/v1.0/me/events/new-event"),
            ("DELETE", "/v1.0/me/events/old-event"),
            ("PATCH", "/v1.0/me/events/new-event"),
        ]
        patches = [
            json.loads(request.content)
            for request in requests
            if request.method == "PATCH" and request.url.path == "/v1.0/me/events/new-event"
        ]
        assert [patch["singleValueExtendedProperties"][0]["value"] for patch in patches] == ["2", "0"]
    finally:
        destination.close()


def test_graph_calendar_listing_and_readback_skip_attachment_downloads():
    requests = []
    event = {**_graph_event(ref="event-1"), "hasAttachments": True}

    def handler(request):
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.method == "GET" and path == "/v1.0/me/calendars/calendar-1/events":
            return _response(request, {"value": [event]})
        if request.method == "GET" and path == "/v1.0/me/events/event-1":
            return _response(
                request,
                {
                    **event,
                    "singleValueExtendedProperties": [{"id": UID_PROPERTY_ID, "value": "event-uid"}],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        [item] = destination.items(destination.collections[0])
        assert ics_to_graph_event(item.data)[3] == []
        _, data = destination.get("event-1")
        assert ics_to_graph_event(data)[3] == []
        assert not any("/attachments" in request.url.path for request in requests)
    finally:
        destination.close()


def test_graph_calendar_destination_get_preserves_extended_uid_and_etag():
    def handler(request):
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/events/event-1":
            return _response(
                request,
                {
                    **_graph_event(ref="event-1", uid="graph-ical-uid", etag='W/"etag"'),
                    "singleValueExtendedProperties": [{"id": UID_PROPERTY_ID, "value": "exact-source-uid"}],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        etag, data = destination.get("event-1")
        decoded = list(_decode_objects(data, "calendars"))
        assert etag == 'W/"etag"'
        assert len(decoded) == 1
        assert decoded[0].uid == "exact-source-uid"
    finally:
        destination.close()


def test_graph_calendar_destination_logs_and_continues_for_unmatched_occurrence(caplog):
    def handler(request):
        if request.url.path == "/v1.0/me/calendars":
            return _response(request, {"value": [{"id": "calendar-1", "name": "Personal"}]})
        if request.url.path == "/v1.0/me/calendars/calendar-1/events" and request.method == "POST":
            return _response(request, {"id": "series-1"}, status=201)
        if request.url.path.endswith("/instances"):
            return _response(request, {"value": []})
        if request.method == "PATCH":
            return _response(request, {}, status=204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    destination = _calendar_destination(handler).connect()
    try:
        data = _calendar_ics(
            _event_block(
                "series-uid",
                "DTSTART:20240701T160000Z",
                "DTEND:20240701T170000Z",
                "RRULE:FREQ=DAILY;COUNT=2",
                "EXDATE:20240702T160000Z",
                "SUMMARY:Series",
            )
        )
        with caplog.at_level("WARNING"):
            assert destination.put(destination.collections[0], "series.ics", data) == "series-1"
        assert any(
            "series-uid" in record.message and "2024-07-02" in record.message for record in caplog.records
        )
    finally:
        destination.close()


def test_graph_contacts_and_calendar_destination_options():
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
    assert graph_calendar.validate() == []
    assert graph_calendar.two_way_kinds() == []
    graph_calendar.options.two_way = True
    assert graph_calendar.two_way_kinds() == []
    assert any("Two-way sync needs mail" in error for error in graph_calendar.validate())

    no_account_calendar = JobConfig(
        "calendar",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {"source": None, "dest": None},
            "calendars": {
                "source": Endpoint("file", files=["calendar.ics"]),
                "dest": Endpoint("graph"),
            },
        },
        Options(),
    )
    assert any("saved Microsoft 365 / Outlook account" in error for error in no_account_calendar.validate())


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

        def get_bytes(self, _path):
            return None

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


def test_file_source_graph_calendar_destination_creates_resumes_and_patches(tmp_path, monkeypatch):
    state = {"calendars": {}, "events": {}, "calendars_created": 0, "created": 0, "patches": []}

    class InMemoryGraph:
        def __init__(self, _endpoint, transport=None):
            pass

        def iter_values(self, path, _params=None, headers=None):
            if path == "/me/calendars":
                yield from (dict(calendar) for calendar in state["calendars"].values())
            elif path.endswith("/calendar-1/events"):
                yield from (dict(event) for event in state["events"].values())

        def post(self, path, body):
            if path == "/me/calendars":
                state["calendars_created"] += 1
                calendar = {"id": "calendar-1", "name": body["name"]}
                state["calendars"][calendar["id"]] = calendar
                return calendar
            assert path == "/me/calendars/calendar-1/events"
            state["created"] += 1
            ref = f"graph-event-{state['created']}"
            state["events"][ref] = {
                **body,
                "id": ref,
                "iCalUId": body["singleValueExtendedProperties"][0]["value"],
                "@odata.etag": f'W/"event-{state["created"]}"',
                "type": "singleInstance",
            }
            return {"id": ref}

        def patch(self, path, body, headers=None):
            ref = path.rsplit("/", 1)[-1]
            state["events"][ref].update(body)
            state["events"][ref]["@odata.etag"] = f'W/"patch-{len(state["patches"]) + 1}"'
            state["patches"].append((ref, body, headers))
            return {}

        def close(self):
            return None

    monkeypatch.setattr("emailsync.dav.graph_dest.GraphClient", InMemoryGraph)
    source_file = tmp_path / "Calendar.ics"
    source_file.write_text(
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "BEGIN:VEVENT\n"
        "UID:calendar-event-1\n"
        "DTSTART:20240701T160000Z\n"
        "DTEND:20240701T170000Z\n"
        "SUMMARY:Before\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )
    config = JobConfig(
        "File to Graph calendar",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {"source": None, "dest": None},
            "calendars": {
                "source": Endpoint("file", files=[str(source_file)]),
                "dest": Endpoint("graph"),
            },
        },
        Options(verify=False),
    )
    store = Store(tmp_path / "graph-calendar-pipeline.db")
    job_id = store.create_job("File to Graph calendar", {}, None)

    def run():
        return DavMigration(store, job_id, "calendars", config, RunControl()).run()

    assert run().status == "completed"
    assert state["calendars_created"] == 1
    assert state["created"] == 1
    assert state["patches"] == []

    assert run().status == "completed"
    assert state["calendars_created"] == 1
    assert state["created"] == 1
    assert state["patches"] == []

    source_file.write_text(
        "BEGIN:VCALENDAR\n"
        "VERSION:2.0\n"
        "BEGIN:VEVENT\n"
        "UID:calendar-event-1\n"
        "DTSTART:20240701T160000Z\n"
        "DTEND:20240701T170000Z\n"
        "SUMMARY:After\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )
    assert run().status == "completed"
    assert state["calendars_created"] == 1
    assert state["created"] == 1
    assert len(state["patches"]) == 1
    assert state["events"]["graph-event-1"]["subject"] == "After"
