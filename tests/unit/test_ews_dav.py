import base64
import datetime as dt
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from exchangelib.attachments import FileAttachment
from exchangelib.errors import ErrorItemNotFound, ErrorServerBusy
from exchangelib.ewsdatetime import EWSDateTime, EWSTimeZone
from exchangelib.items import Contact, DistributionList
from exchangelib.recurrence import (
    AbsoluteMonthlyPattern,
    AbsoluteYearlyPattern,
    DailyPattern,
    DailyRegeneration,
    EndDatePattern,
    NoEndPattern,
    NumberedPattern,
    RelativeMonthlyPattern,
    RelativeYearlyPattern,
    WeeklyPattern,
)
from exchangelib.version import EXCHANGE_2010, EXCHANGE_2013

from emailsync import db
from emailsync.dav import ews_source, graph_source
from emailsync.dav.ews_convert import ews_contact_to_graph, ews_event_to_graph
from emailsync.dav.ews_source import EwsDavSource
from emailsync.dav.graph_convert import (
    GRAPH_ATTACHMENT_PREFIX,
    add_vcard_photo,
    contact_to_vcard,
    event_to_ics,
    graph_attachment_placeholders,
)
from emailsync.dav.pipeline import DavMigration, _make_source
from emailsync.dav.source import DavItem, DavScope
from emailsync.errors import PermanentError, TransientError
from emailsync.jobs.control import RunControl
from emailsync.options import CALENDARS_SOURCE_TYPES, CONTACTS_SOURCE_TYPES, Endpoint, JobConfig, Options


class _Zone(dt.tzinfo):
    def __init__(self, ms_id):
        self.ms_id = ms_id

    def utcoffset(self, _value):
        return dt.timedelta(hours=-8)

    def dst(self, _value):
        return dt.timedelta()

    def tzname(self, _value):
        return self.ms_id


class _Body:
    body_type = "HTML"

    def __str__(self):
        return "<p>Project &amp; planning</p><div>Next steps</div>"


def _event(**overrides):
    values = {
        "id": "event-1",
        "changekey": "change-1",
        "type": "Single",
        "uid": "uid-1",
        "subject": "Planning",
        "text_body": "Discuss schedule",
        "body": None,
        "start": dt.datetime(2024, 1, 1, 17, tzinfo=dt.UTC),
        "end": dt.datetime(2024, 1, 1, 18, tzinfo=dt.UTC),
        "_start_timezone": _Zone("Pacific Standard Time"),
        "_end_timezone": _Zone("Pacific Standard Time"),
        "is_all_day": False,
        "is_cancelled": False,
        "location": "Room 1",
        "organizer": SimpleNamespace(name="Organizer", email_address="organizer@example.test"),
        "required_attendees": [],
        "optional_attendees": [],
        "resources": [],
        "legacy_free_busy_status": "Busy",
        "sensitivity": "Normal",
        "categories": [],
        "reminder_is_set": False,
        "reminder_minutes_before_start": 0,
        "datetime_created": None,
        "last_modified_time": None,
        "recurrence": None,
        "modified_occurrences": [],
        "deleted_occurrences": [],
        "attachments": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _recurring(pattern, boundary=None, **overrides):
    return _event(
        type="RecurringMaster",
        recurrence=SimpleNamespace(
            pattern=pattern,
            boundary=boundary or NoEndPattern(start=dt.date(2024, 1, 1)),
        ),
        **overrides,
    )


def _attachment_placeholder_data(event_id="event/1", attachment_id="attachment/1"):
    mapped = ews_event_to_graph(_event(id=event_id), exceptions=[], cancelled_dates=[])
    uri = GRAPH_ATTACHMENT_PREFIX + quote(event_id, safe="") + "/" + quote(attachment_id, safe="")
    return event_to_ics(
        mapped,
        attachment_placeholders=[("agenda.txt", "text/plain", 7, uri)],
    )


def test_ews_contact_fields_and_phone_overflow_use_graph_contact_shape():
    contact = SimpleNamespace(
        id="contact-1",
        changekey="change-1",
        display_name="Dr Ada Example",
        given_name="Ada",
        surname="Example",
        middle_name="Lovelace",
        complete_name=SimpleNamespace(title="Dr."),
        nickname="Ada",
        initials="A.E.",
        generation="III",
        company_name="Analytical Engines",
        department="Research",
        job_title="Engineer",
        profession="Mathematician",
        manager="Charles Babbage",
        assistant_name="Grace Hopper",
        office="London",
        email_addresses={
            "EmailAddress3": SimpleNamespace(email="third@example.test"),
            "EmailAddress1": SimpleNamespace(email="first@example.test"),
            "EmailAddress2": SimpleNamespace(email="second@example.test"),
        },
        phone_numbers={
            "OtherTelephone": "+1-555-0999",
            "MobilePhone": "+1-555-0103",
            "BusinessPhone": "+1-555-0101",
            "HomePhone": "+1-555-0102",
            "BusinessFax": "+1-555-0199",
        },
        physical_addresses={
            "Business": SimpleNamespace(
                street="10 Work Road", city="London", state="LDN", zipcode="SW1", country="UK"
            ),
            "Home": SimpleNamespace(street="2 Home Street", city="York"),
            "Other": SimpleNamespace(street="1 Other Road"),
        },
        im_addresses={"ImAddress1": "ada@example.test"},
        business_homepage="https://example.test",
        birthday=dt.date(1815, 12, 10),
        spouse_name="William King",
        children=["Byron"],
        text_body=None,
        body=_Body(),
        categories=["Friends"],
        last_modified_time=EWSDateTime(2024, 1, 2, 3, tzinfo=EWSTimeZone.from_ms_id("Pacific Standard Time")),
    )

    mapped = ews_contact_to_graph(contact)

    assert [email["address"] for email in mapped["emailAddresses"]] == [
        "first@example.test",
        "second@example.test",
        "third@example.test",
    ]
    assert mapped["businessPhones"] == ["+1-555-0101"]
    assert mapped["homePhones"] == ["+1-555-0102"]
    assert mapped["mobilePhone"] == "+1-555-0103"
    assert mapped["businessAddress"]["postalCode"] == "SW1"
    assert mapped["homeAddress"]["city"] == "York"
    assert mapped["otherAddress"]["street"] == "1 Other Road"
    assert mapped["personalNotes"].startswith("Project & planning\nNext steps")
    assert mapped["lastModifiedDateTime"] == "2024-01-02T11:00:00.0000000Z"
    assert "Initials: A.E." in mapped["personalNotes"]
    assert "Manager: Charles Babbage" in mapped["personalNotes"]
    assert "BusinessFax: +1-555-0199" in mapped["personalNotes"]
    assert "OtherTelephone: +1-555-0999" in mapped["personalNotes"]
    assert "Children: Byron" in mapped["personalNotes"]
    vcard = contact_to_vcard(mapped)
    assert "EMAIL;TYPE=INTERNET" in vcard
    assert "TEL;TYPE=WORK,VOICE:+1-555-0101" in vcard
    assert "ADR;TYPE=WORK:;;10 Work Road;London;LDN;SW1;UK" in vcard
    assert "NOTE:Project & planning\\nNext steps" in vcard


def test_ews_contact_photo_uses_the_shared_graph_photo_helper():
    mapped = ews_contact_to_graph(
        SimpleNamespace(id="contact-1", display_name="Person", categories=[]),
        photo=(b"jpeg-data", "image/jpeg"),
    )
    vcard = contact_to_vcard(mapped)

    assert ews_source.add_vcard_photo is graph_source.add_vcard_photo is add_vcard_photo
    assert "PHOTO;ENCODING=b;TYPE=JPEG:" in add_vcard_photo(vcard, *mapped["photo"])


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (DailyPattern(interval=2), {"type": "daily", "interval": 2}),
        (
            WeeklyPattern(
                interval=1,
                weekdays=["Monday", "Wednesday"],
                first_day_of_week="Sunday",
            ),
            {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday", "wednesday"],
                "firstDayOfWeek": "sunday",
            },
        ),
        (
            AbsoluteMonthlyPattern(interval=2, day_of_month=15),
            {"type": "absoluteMonthly", "interval": 2, "dayOfMonth": 15},
        ),
        (
            RelativeMonthlyPattern(interval=1, weekday="Tuesday", week_number="Second"),
            {
                "type": "relativeMonthly",
                "interval": 1,
                "daysOfWeek": ["tuesday"],
                "index": "second",
            },
        ),
        (
            AbsoluteYearlyPattern(month="June", day_of_month=12),
            {"type": "absoluteYearly", "interval": 1, "dayOfMonth": 12, "month": 6},
        ),
        (
            RelativeYearlyPattern(weekday="Monday", week_number="First", month="June"),
            {
                "type": "relativeYearly",
                "interval": 1,
                "daysOfWeek": ["monday"],
                "index": "first",
                "month": 6,
            },
        ),
        (
            RelativeMonthlyPattern(interval=1, weekday="Weekday", week_number="Last"),
            {
                "type": "relativeMonthly",
                "interval": 1,
                "daysOfWeek": ["weekday"],
                "index": "last",
            },
        ),
        (
            RelativeMonthlyPattern(interval=1, weekday="WeekendDay", week_number="First"),
            {
                "type": "relativeMonthly",
                "interval": 1,
                "daysOfWeek": ["weekend"],
                "index": "first",
            },
        ),
    ],
)
def test_ews_recurrence_patterns_map_into_graph_and_ics(pattern, expected):
    mapped = ews_event_to_graph(_recurring(pattern), exceptions=(), cancelled_dates=())

    assert mapped["recurrence"]["pattern"] == expected
    assert mapped["recurrence"]["range"] == {
        "type": "noEnd",
        "startDate": "2024-01-01",
        "recurrenceTimeZone": "Pacific Standard Time",
    }
    assert b"RRULE:" in event_to_ics(mapped)


@pytest.mark.parametrize(
    ("boundary", "expected"),
    [
        (NoEndPattern(start=dt.date(2024, 1, 2)), {"type": "noEnd"}),
        (
            EndDatePattern(start=dt.date(2024, 1, 2), end=dt.date(2024, 6, 1)),
            {"type": "endDate", "endDate": "2024-06-01"},
        ),
        (
            NumberedPattern(start=dt.date(2024, 1, 2), number=8),
            {"type": "numbered", "numberOfOccurrences": 8},
        ),
    ],
)
def test_ews_recurrence_boundaries(boundary, expected):
    mapped = ews_event_to_graph(
        _recurring(DailyPattern(interval=1), boundary), exceptions=(), cancelled_dates=()
    )

    assert mapped["recurrence"]["range"] == {
        **expected,
        "startDate": "2024-01-02",
        "recurrenceTimeZone": "Pacific Standard Time",
    }


def test_ews_recurrence_regeneration_is_rejected():
    with pytest.raises(PermanentError, match="Unsupported EWS recurrence pattern DailyRegeneration"):
        ews_event_to_graph(
            _recurring(DailyRegeneration(interval=1)),
            exceptions=(),
            cancelled_dates=(),
        )


def test_ews_exception_and_cancelled_occurrence_timezone_mapping():
    master = _recurring(DailyPattern(interval=1))
    moved = _event(
        id="exception-1",
        type="Occurrence",
        subject="Moved meeting",
        start=dt.datetime(2024, 1, 8, 20, tzinfo=dt.UTC),
        end=dt.datetime(2024, 1, 8, 21, tzinfo=dt.UTC),
    )
    original_start = dt.datetime(2024, 1, 8, 17, tzinfo=dt.UTC)
    cancelled_start = dt.datetime(2024, 1, 9, 1, tzinfo=dt.UTC)

    mapped = ews_event_to_graph(
        master,
        exceptions=[(moved, original_start)],
        cancelled_dates=[cancelled_start],
    )

    assert mapped["exceptionOccurrences"][0]["type"] == "exception"
    assert mapped["exceptionOccurrences"][0]["originalStart"] == "2024-01-08T17:00:00.0000000Z"
    assert mapped["cancelledOccurrences"][0].endswith("2024-01-08")
    ews_cancelled = ews_event_to_graph(
        master,
        exceptions=(),
        cancelled_dates=[EWSDateTime(2024, 1, 9, 1, tzinfo=EWSTimeZone.from_ms_id("UTC"))],
    )
    assert ews_cancelled["cancelledOccurrences"][0].endswith("2024-01-08")
    ics = event_to_ics(
        mapped,
        exceptions=mapped["exceptionOccurrences"],
        cancelled=mapped["cancelledOccurrences"],
    ).decode()
    assert "RECURRENCE-ID;TZID=America/Los_Angeles:20240108T090000" in ics
    assert "EXDATE;TZID=America/Los_Angeles:20240108T090000" in ics


def test_ews_all_day_dates():
    ews_date = _event(
        start=dt.date(2024, 5, 1),
        end=dt.date(2024, 5, 1),
        is_all_day=True,
    )
    mapped_date = ews_event_to_graph(ews_date, exceptions=(), cancelled_dates=())
    assert mapped_date["isAllDay"] is True
    assert mapped_date["start"]["dateTime"] == "2024-05-01T00:00:00.0000000"
    assert mapped_date["end"]["dateTime"] == "2024-05-02T00:00:00.0000000"
    assert "DTSTART;VALUE=DATE:20240501" in event_to_ics(mapped_date).decode()
    assert "DTEND;VALUE=DATE:20240502" in event_to_ics(mapped_date).decode()


def test_ews_all_day_dates_use_raw_appointment_whole_values_across_spring_forward():
    zone = EWSTimeZone.from_ms_id("Eastern Standard Time")
    utc = EWSTimeZone.from_ms_id("UTC")
    item = _event(
        start=dt.date(2026, 3, 8),
        end=dt.date(2026, 3, 7),
        is_all_day=True,
        _start_timezone=zone,
        _end_timezone=zone,
        ews_appointment_start_whole=EWSDateTime(2026, 3, 8, 5, tzinfo=utc),
        ews_appointment_end_whole=EWSDateTime(2026, 3, 9, 4, tzinfo=utc),
    )

    mapped = ews_event_to_graph(item, exceptions=(), cancelled_dates=())

    assert mapped["start"]["dateTime"] == "2026-03-08T00:00:00.0000000"
    assert mapped["end"]["dateTime"] == "2026-03-09T00:00:00.0000000"
    assert "DTEND;VALUE=DATE:20260309" in event_to_ics(mapped).decode()


def test_ews_all_day_dates_fall_back_when_raw_appointment_whole_values_are_missing():
    zone = EWSTimeZone.from_ms_id("Eastern Standard Time")
    item = _event(
        start=dt.date(2026, 3, 8),
        end=dt.date(2026, 3, 7),
        is_all_day=True,
        _start_timezone=zone,
        _end_timezone=zone,
    )

    mapped = ews_event_to_graph(item, exceptions=(), cancelled_dates=())

    assert mapped["start"]["dateTime"] == "2026-03-08T00:00:00.0000000"
    assert mapped["end"]["dateTime"] == "2026-03-08T00:00:00.0000000"


def test_ews_all_day_dates_use_decoded_dates_when_raw_boundaries_have_no_timezone():
    utc = EWSTimeZone.from_ms_id("UTC")
    item = _event(
        start=dt.date(2026, 3, 29),
        end=dt.date(2026, 3, 29),
        is_all_day=True,
        _start_timezone=None,
        _end_timezone=None,
        ews_appointment_start_whole=EWSDateTime(2026, 3, 28, 23, tzinfo=utc),
        ews_appointment_end_whole=EWSDateTime(2026, 3, 29, 22, tzinfo=utc),
    )

    mapped = ews_event_to_graph(item, exceptions=(), cancelled_dates=())

    assert mapped["start"]["dateTime"] == "2026-03-29T00:00:00.0000000"
    assert mapped["end"]["dateTime"] == "2026-03-30T00:00:00.0000000"


def test_ews_midnight_utc_appointment_is_not_inferred_all_day():
    midnight = _event(
        start=dt.datetime(2024, 5, 1, tzinfo=dt.UTC),
        end=dt.datetime(2024, 5, 2, tzinfo=dt.UTC),
        _start_timezone=dt.UTC,
        _end_timezone=dt.UTC,
        is_all_day=False,
    )
    mapped_midnight = ews_event_to_graph(midnight, exceptions=(), cancelled_dates=())
    assert mapped_midnight["isAllDay"] is False
    assert mapped_midnight["start"]["dateTime"] == "2024-05-01T00:00:00.0000000"
    assert mapped_midnight["end"]["dateTime"] == "2024-05-02T00:00:00.0000000"


def test_ews_calendar_prefers_text_body_and_strips_html_fallback():
    preferred = ews_event_to_graph(
        _event(text_body="Preferred text", body=_Body()),
        exceptions=(),
        cancelled_dates=(),
    )
    assert preferred["body"] == {"content": "Preferred text", "contentType": "text"}

    item = _event(text_body=None, body=_Body())

    mapped = ews_event_to_graph(item, exceptions=(), cancelled_dates=())

    assert mapped["body"] == {"content": "Project & planning\nNext steps", "contentType": "text"}

    class PlainBody:
        body_type = "Text"

        def __str__(self):
            return "Plain body"

    mapped_plain = ews_event_to_graph(
        _event(text_body=None, body=PlainBody()),
        exceptions=(),
        cancelled_dates=(),
    )
    assert mapped_plain["body"] == {"content": "Plain body", "contentType": "text"}


def test_ews_calendar_fields_and_attendees_map_to_graph():
    attendee = SimpleNamespace(
        mailbox=SimpleNamespace(name="Guest", email_address="guest@example.test"),
        response_type="Tentative",
    )
    mapped = ews_event_to_graph(
        _event(
            required_attendees=[attendee],
            optional_attendees=[attendee],
            resources=[attendee],
            legacy_free_busy_status="Tentative",
            sensitivity="Private",
            reminder_is_set=True,
            reminder_minutes_before_start=10,
        ),
        exceptions=(),
        cancelled_dates=(),
    )

    assert mapped["iCalUId"] == "uid-1"
    assert mapped["showAs"] == "Tentative"
    assert mapped["sensitivity"] == "Private"
    assert mapped["isReminderOn"] is True
    assert mapped["reminderMinutesBeforeStart"] == 10
    assert [item["type"] for item in mapped["attendees"]] == ["required", "optional", "resource"]
    assert mapped["attendees"][0]["status"]["response"] == "tentativelyAccepted"


def _folder(folder_id, name, folder_class, parent_id="root", account=None):
    return SimpleNamespace(
        id=folder_id,
        name=name,
        folder_class=folder_class,
        parent_folder_id=SimpleNamespace(id=parent_id),
        account=account,
    )


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("contacts", ["Contacts", "contacts (2)", "Contacts › Client_Team"]),
        ("calendars", ["Calendar"]),
    ],
)
def test_ews_collection_paths_filter_folder_classes_and_deduplicate(kind, expected):
    account = SimpleNamespace()
    root = SimpleNamespace(id="root")
    folders = [
        _folder("c1", "Contacts", "IPF.Contact", account=account),
        _folder("c2", "contacts", "IPF.Contact.Personal", account=account),
        _folder("c3", "Client/Team", "IPF.Contact", "c1", account),
        _folder("cal", "Calendar", "IPF.Appointment", account=account),
        _folder("mail", "Inbox", "IPF.Note", account=account),
        _folder("task", "Tasks", "IPF.Task", account=account),
    ]
    root.walk = lambda: iter(folders)
    account.msg_folder_root = root
    source = EwsDavSource(Endpoint("ews"), kind)
    source.account = account

    scopes = source.scopes()

    assert [scope.name for scope in scopes] == expected
    assert [scope.collection["id"] for scope in scopes] == (
        ["c1", "c2", "c3"] if kind == "contacts" else ["cal"]
    )


def test_ews_source_lists_single_and_master_items_with_attachment_placeholders():
    account = SimpleNamespace(version=SimpleNamespace(build=EXCHANGE_2013))
    folder = _folder("calendar-id", "Calendar", "IPF.Appointment", account=account)
    attachment = FileAttachment(
        name="agenda.txt",
        content_type="text/plain",
        size=7,
        attachment_id=SimpleNamespace(id="attachment/1"),
        content=b"payload",
    )
    event = _event(
        id="event/1",
        attachments=[attachment],
    )
    attachment.parent_item = event
    event.account = account
    master = _recurring(
        DailyPattern(interval=1),
        id="master-id",
        uid="master-uid",
        subject="Weekly",
    )
    ignored = _event(id="occurrence", type="Occurrence")

    class Query:
        def __init__(self):
            self.page_size = None

        def only(self, *fields):
            self.fields = fields
            return self

        def __iter__(self):
            return iter([event, master, ignored])

    query = Query()
    folder.all = lambda: query
    root = SimpleNamespace(id="root", walk=lambda: iter([folder]))
    account.msg_folder_root = root
    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = account

    scopes = source.scopes()
    items = source.items(scopes[0])

    assert [item.uid for item in items] == ["uid-1", "master-uid"]
    assert items[0].ref == "event/1"
    assert items[0].etag == "change-1"
    assert query.page_size == 500
    placeholders = graph_attachment_placeholders(items[0].data)
    assert len(placeholders) == 1
    assert placeholders[0][0] == (
        GRAPH_ATTACHMENT_PREFIX + quote("event/1", safe="") + "/" + quote("attachment/1", safe="")
    )

    materialized = source.materialize(items[0].data)
    assert GRAPH_ATTACHMENT_PREFIX.encode() not in materialized
    assert base64.b64encode(b"payload") in materialized
    assert ("event/1", "attachment/1") not in source._attachments


def test_ews_source_skips_distribution_lists_and_non_contact_items(caplog):
    account = SimpleNamespace(version=SimpleNamespace(build=EXCHANGE_2013))
    folder = _folder("contacts-id", "Contacts", "IPF.Contact", account=account)
    contact = Contact(id="contact-1", changekey="change-1", display_name="Person")
    distribution_list = DistributionList(id="group-1", display_name="Group")
    unknown = SimpleNamespace(id="unknown-1")

    class Query:
        def only(self, *_fields):
            return self

        def __iter__(self):
            return iter([contact, distribution_list, unknown])

    folder.all = Query
    account.msg_folder_root = SimpleNamespace(id="root", walk=lambda: iter([folder]))
    source = EwsDavSource(Endpoint("ews"), "contacts")
    source.account = account

    items = source.items(source.scopes()[0])

    assert len(items) == 1
    assert items[0].ref == "contact-1"
    warnings = [record for record in caplog.records if "non-contact item(s)" in record.getMessage()]
    assert len(warnings) == 1
    assert "2 non-contact item(s)" in warnings[0].getMessage()
    assert "Contacts" in warnings[0].getMessage()


@pytest.mark.parametrize("kind", ["contacts", "calendars"])
@pytest.mark.parametrize(
    ("build", "supports_text_body"),
    [(EXCHANGE_2010, False), (EXCHANGE_2013, True)],
)
def test_ews_listing_requests_text_body_only_when_supported(kind, build, supports_text_body):
    account = SimpleNamespace(version=SimpleNamespace(build=build))
    folder = SimpleNamespace(account=account)

    class Query:
        def only(self, *fields):
            self.fields = fields
            return self

        def __iter__(self):
            return iter(())

    query = Query()
    folder.all = lambda: query
    source = EwsDavSource(Endpoint("ews"), kind)
    source.account = account

    source._listing(folder, SimpleNamespace(name="Collection"))

    assert ("text_body" in query.fields) is supports_text_body
    if kind == "calendars":
        assert {
            "ews_appointment_start_whole",
            "ews_appointment_end_whole",
        }.issubset(query.fields)


@pytest.mark.parametrize(
    ("build", "supports_text_body"),
    [(EXCHANGE_2010, False), (EXCHANGE_2013, True)],
)
def test_ews_modified_occurrence_requests_text_body_only_when_supported(build, supports_text_body):
    account = SimpleNamespace(version=SimpleNamespace(build=build))
    calls = []
    account.fetch = lambda **kwargs: calls.append(kwargs) or [SimpleNamespace()]
    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = account

    source._modified_occurrences(
        SimpleNamespace(modified_occurrences=[SimpleNamespace(id="exception", changekey="change")])
    )

    assert ("text_body" in calls[0]["only_fields"]) is supports_text_body
    assert {
        "ews_appointment_start_whole",
        "ews_appointment_end_whole",
    }.issubset(calls[0]["only_fields"])


def test_ews_materialize_fetches_attachment_when_cache_misses():
    account = SimpleNamespace()
    attachment = FileAttachment(
        name="agenda.txt",
        content_type="text/plain",
        size=7,
        attachment_id=SimpleNamespace(id="attachment/1"),
        content=b"payload",
    )
    parent = SimpleNamespace(attachments=[attachment], account=None)
    attachment.parent_item = parent
    calls = []

    def fetch(**kwargs):
        calls.append(kwargs)
        return [parent]

    account.fetch = fetch
    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = account

    materialized = source.materialize(_attachment_placeholder_data())

    assert calls == [{"ids": ["event/1"], "only_fields": ["attachments"]}]
    assert ("event/1", "attachment/1") not in source._attachments
    assert parent.account is account
    assert GRAPH_ATTACHMENT_PREFIX.encode() not in materialized
    assert base64.b64encode(b"payload") in materialized


@pytest.mark.parametrize(
    "result",
    ["empty", "item-not-found", "attachment-not-found"],
)
def test_ews_materialize_drops_only_missing_fetched_attachments(result, caplog):
    account = SimpleNamespace()

    def fetch(**_kwargs):
        if result == "empty":
            return []
        if result == "item-not-found":
            return [ErrorItemNotFound("event disappeared")]
        return [SimpleNamespace(attachments=[])]

    account.fetch = fetch
    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = account

    materialized = source.materialize(_attachment_placeholder_data())

    assert GRAPH_ATTACHMENT_PREFIX.encode() not in materialized
    assert "disappeared before it could be downloaded" in caplog.text


def test_ews_materialize_propagates_transient_cache_miss_errors():
    account = SimpleNamespace(fetch=lambda **_kwargs: (_ for _ in ()).throw(ErrorServerBusy("busy")))
    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = account

    with pytest.raises(TransientError, match="Temporary EWS connection error"):
        source.materialize(_attachment_placeholder_data())


def test_ews_materialize_drops_attachment_when_cached_content_disappears(caplog):
    class MissingAttachment:
        parent_item = SimpleNamespace(account=None)

        @property
        def content(self):
            raise ErrorItemNotFound("attachment disappeared")

    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = SimpleNamespace()
    source._attachments[("event/1", "attachment/1")] = MissingAttachment()

    materialized = source.materialize(_attachment_placeholder_data())

    assert GRAPH_ATTACHMENT_PREFIX.encode() not in materialized
    assert "disappeared before download" in caplog.text


def test_ews_materialize_propagates_transient_cached_content_errors():
    class BusyAttachment:
        parent_item = SimpleNamespace(account=None)

        @property
        def content(self):
            raise ErrorServerBusy("busy")

    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = SimpleNamespace()
    source._attachments[("event/1", "attachment/1")] = BusyAttachment()

    with pytest.raises(TransientError, match="Temporary EWS connection error"):
        source.materialize(_attachment_placeholder_data())
    assert ("event/1", "attachment/1") not in source._attachments


def test_ews_materialize_releases_attachment_cache_when_content_is_skipped(monkeypatch):
    monkeypatch.setattr(ews_source, "MAX_ATTACHMENT_BYTES", 4)
    attachment = FileAttachment(
        name="agenda.txt",
        content_type="text/plain",
        size=7,
        attachment_id=SimpleNamespace(id="attachment/1"),
        content=b"large",
    )
    attachment.parent_item = SimpleNamespace(account=None)
    source = EwsDavSource(Endpoint("ews"), "calendars")
    source.account = SimpleNamespace()
    source._attachments[("event/1", "attachment/1")] = attachment

    materialized = source.materialize(_attachment_placeholder_data())

    assert GRAPH_ATTACHMENT_PREFIX.encode() not in materialized
    assert ("event/1", "attachment/1") not in source._attachments


def test_ews_event_attachments_skip_inline_and_oversized_files(caplog):
    inline = FileAttachment(name="inline.png", is_inline=True, content=b"")
    large = FileAttachment(name="large.bin", size=30 * 1024 * 1024, content=b"")
    item = _event(attachments=[inline, large])
    source = EwsDavSource(Endpoint("ews"), "calendars")

    assert source._event_attachments(item) == []
    assert "inline attachments are not copied" in caplog.text
    assert "exceeds the 25 MiB limit" in caplog.text


def test_ews_source_factory_passes_shared_photo_and_attachment_options():
    options = Options(graph_contact_photos=False, graph_event_attachments=False)

    source = _make_source(Endpoint("ews"), "contacts", options)

    assert isinstance(source, EwsDavSource)
    assert source.graph_contact_photos is False
    assert source.graph_event_attachments is False
    assert "ews" in CONTACTS_SOURCE_TYPES
    assert "ews" in CALENDARS_SOURCE_TYPES


def test_ews_source_writes_are_read_only():
    source = EwsDavSource(Endpoint("ews"), "contacts")

    for operation in (
        lambda: source.put({}, "person.vcf", b""),
        lambda: source.update({}, "ref", "etag", b""),
        lambda: source.delete("ref", "etag"),
        lambda: source.get("ref"),
    ):
        with pytest.raises(PermanentError, match="read-only sources"):
            operation()


def test_ews_job_validation_accepts_only_source_endpoints_and_keeps_them_one_way():
    config = JobConfig(
        "EWS DAV",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {
                "source": Endpoint(
                    "ews",
                    url="http://mail.test/EWS/Exchange.asmx",
                    username="alice@example.test",
                    password="secret",
                ),
                "dest": Endpoint(
                    "carddav", url="https://dav.test/contacts", username="alice", password="secret"
                ),
            },
            "calendars": {
                "source": Endpoint(
                    "ews",
                    url="http://mail.test/EWS/Exchange.asmx",
                    username="alice@example.test",
                    password="secret",
                ),
                "dest": Endpoint(
                    "caldav", url="https://dav.test/calendars", username="alice", password="secret"
                ),
            },
        },
        Options(),
    )

    assert config.validate() == []
    assert config.two_way_kinds() == []
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    assert any("Two-way sync needs mail" in error for error in config.validate())
    config.options.two_way = False
    config.endpoints["contacts"]["dest"] = Endpoint(
        "ews",
        url="http://mail.test/EWS/Exchange.asmx",
        username="alice@example.test",
        password="secret",
    )
    assert config.validate() == []


def test_ews_dav_dry_run_does_not_materialize_attachment_placeholders(tmp_path):
    data = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event\r\n"
        b"DTSTART:20240101T120000Z\r\nATTACH;VALUE=URI:"
        + GRAPH_ATTACHMENT_PREFIX.encode()
        + b"event%2F1/attachment%2F1\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    class Source:
        def connect(self):
            return self

        def scopes(self):
            return [DavScope("Calendar", {"id": "calendar"})]

        def items(self, _scope):
            return [DavItem("event", data, "fingerprint")]

        def materialize(self, _data):
            raise AssertionError("dry-run must not materialize data")

        def close(self):
            return None

    class Destination:
        collections = [{"href": "calendar", "displayname": "Calendar"}]
        direct = False
        home = "home"

        def connect(self):
            return self

        def items(self, _collection):
            return []

        def close(self):
            return None

    store = db.Store(tmp_path / "dry-run.db")
    job_id = store.create_job("EWS DAV dry run", {}, None)
    config = JobConfig(
        "EWS DAV dry run",
        {
            "mail": {"source": None, "dest": None},
            "contacts": {"source": None, "dest": None},
            "calendars": {
                "source": Endpoint("ews", url="http://mail.test/EWS/Exchange.asmx"),
                "dest": Endpoint("caldav", url="https://dav.test/calendars"),
            },
        },
        Options(dry_run=True, verify=False),
    )

    result = DavMigration(
        store,
        job_id,
        "calendars",
        config,
        RunControl(),
        source_factory=lambda *_args: Source(),
        dest_factory=lambda *_args: Destination(),
    ).run()

    assert result.status == "completed"
