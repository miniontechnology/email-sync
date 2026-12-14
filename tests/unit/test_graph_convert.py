import datetime as dt

import pytest
from icalendar import Calendar

from emailsync.dav.graph_convert import contact_to_vcard, event_to_ics
from emailsync.dav.source import _decode_objects

try:
    from dateutil.rrule import rrulestr
except ImportError:
    rrulestr = None


def _event(**overrides):
    value = {
        "id": "event-id",
        "iCalUId": "event-uid",
        "subject": "Planning",
        "body": {"content": "Agenda"},
        "start": {"dateTime": "2024-07-01T16:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2024-07-01T17:00:00.0000000", "timeZone": "UTC"},
        "originalStartTimeZone": "Pacific Standard Time",
        "originalEndTimeZone": "Pacific Standard Time",
        "isAllDay": False,
        "lastModifiedDateTime": "2024-06-01T12:00:00Z",
    }
    value.update(overrides)
    return value


def _ics_text(value):
    return event_to_ics(value).decode("utf-8")


def _rrule_parts(text):
    unfolded = text.replace("\r\n ", "")
    line = next(line for line in unfolded.splitlines() if line.startswith("RRULE:"))
    return dict(part.split("=", 1) for part in line.removeprefix("RRULE:").split(";"))


def test_contact_to_vcard_maps_all_fields_and_escapes_text():
    contact = {
        "id": "contact-1",
        "displayName": "Ana, Example",
        "surname": "Example;Sr",
        "givenName": "Ana",
        "middleName": "B",
        "title": "Dr.",
        "generation": "Jr.",
        "nickName": "A;B",
        "companyName": "Acme, Inc.",
        "department": "Research",
        "jobTitle": "Engineer\nLead",
        "emailAddresses": [
            {"address": "ana,home@example.com"},
            {"address": "work;1@example.com"},
            {"address": " "},
        ],
        "businessPhones": ["+1,234; ext\\5"],
        "homePhones": ["+1 555 0100"],
        "mobilePhone": "+1 555 0101",
        "homeAddress": {
            "street": "1 Main; St",
            "city": "New\nTown",
            "state": "CA",
            "postalCode": "90000",
            "countryOrRegion": "US",
        },
        "businessAddress": {
            "street": "2 Work St",
            "city": "Los Angeles",
            "state": "CA",
            "postalCode": "90001",
            "countryOrRegion": "US",
        },
        "otherAddress": {
            "street": "3 Other St",
            "city": "Somewhere",
        },
        "birthday": "1990-01-02T00:00:00Z",
        "businessHomePage": "https://example.com",
        "personalNotes": "line 1\r\nline 2; test",
        "categories": ["Friends,Work", "VIP;Team"],
        "lastModifiedDateTime": "2024-01-01T00:00:00Z",
    }

    assert contact_to_vcard(contact) == (
        "BEGIN:VCARD\r\n"
        "VERSION:3.0\r\n"
        "UID:contact-1\r\n"
        "FN:Ana\\, Example\r\n"
        "N:Example\\;Sr;Ana;B;Dr.;Jr.\r\n"
        "NICKNAME:A\\;B\r\n"
        "ORG:Acme\\, Inc.;Research\r\n"
        "TITLE:Engineer\\nLead\r\n"
        "EMAIL;TYPE=INTERNET:ana\\,home@example.com\r\n"
        "EMAIL;TYPE=INTERNET:work\\;1@example.com\r\n"
        "TEL;TYPE=WORK,VOICE:+1\\,234\\; ext\\\\5\r\n"
        "TEL;TYPE=HOME,VOICE:+1 555 0100\r\n"
        "TEL;TYPE=CELL:+1 555 0101\r\n"
        "ADR;TYPE=HOME:;;1 Main\\; St;New\\nTown;CA;90000;US\r\n"
        "ADR;TYPE=WORK:;;2 Work St;Los Angeles;CA;90001;US\r\n"
        "ADR:;;3 Other St;Somewhere;;;\r\n"
        "BDAY:1990-01-02\r\n"
        "URL:https://example.com\r\n"
        "NOTE:line 1\\nline 2\\; test\r\n"
        "CATEGORIES:Friends\\,Work,VIP\\;Team\r\n"
        "REV:2024-01-01T00:00:00Z\r\n"
        "END:VCARD\r\n"
    )


@pytest.mark.parametrize(
    ("contact", "expected"),
    [
        ({"givenName": "Ana", "surname": "Example"}, "FN:Ana Example"),
        ({"emailAddresses": [{"address": "ana@example.com"}]}, "FN:ana@example.com"),
        ({"companyName": "Acme"}, "FN:Acme"),
        ({}, "FN:Unnamed contact"),
    ],
)
def test_contact_fn_fallback_chain(contact, expected):
    vcard = contact_to_vcard(contact)
    assert expected in vcard


def test_contact_folding_preserves_utf8_and_stays_within_75_octets():
    value = "München 東京 " * 10
    vcard = contact_to_vcard({"displayName": value})
    physical_lines = vcard.rstrip("\r\n").split("\r\n")
    assert all(len(line.encode("utf-8")) <= 75 for line in physical_lines)
    unfolded = vcard.replace("\r\n ", "")
    assert f"FN:{value}" in unfolded


def test_timed_event_windows_iana_and_unknown_timezones():
    windows = _ics_text(_event())
    assert "DTSTART;TZID=America/Los_Angeles:20240701T090000" in windows
    assert "BEGIN:VTIMEZONE" in windows
    assert "TZID:America/Los_Angeles" in windows

    iana = _ics_text(_event(originalStartTimeZone="Europe/Paris", originalEndTimeZone="Europe/Paris"))
    assert "DTSTART;TZID=Europe/Paris:20240701T180000" in iana

    unknown = _ics_text(_event(originalStartTimeZone="Unknown Zone", originalEndTimeZone="Unknown Zone"))
    assert "DTSTART:20240701T160000Z" in unknown


def test_fall_back_end_preserves_instant_and_occurs_after_start():
    value = _event(
        start={"dateTime": "2024-11-03T08:30:00Z", "timeZone": "UTC"},
        end={"dateTime": "2024-11-03T09:30:00Z", "timeZone": "UTC"},
        originalStartTimeZone="Pacific Standard Time",
        originalEndTimeZone="Pacific Standard Time",
    )
    data = _ics_text(value)
    assert "DTSTART;TZID=America/Los_Angeles:20241103T013000" in data
    assert "DTEND:20241103T093000Z" in data

    parsed = Calendar.from_ical(data).walk("VEVENT")[0]
    assert parsed.decoded("dtend") > parsed.decoded("dtstart")

    second_occurrence = _event(
        start={"dateTime": "2024-11-03T09:30:00Z", "timeZone": "UTC"},
        end={"dateTime": "2024-11-03T10:30:00Z", "timeZone": "UTC"},
        originalStartTimeZone="Pacific Standard Time",
        originalEndTimeZone="Pacific Standard Time",
    )
    assert "DTSTART:20241103T093000Z" in _ics_text(second_occurrence)

    recurring_second_occurrence = _event(
        **{
            **second_occurrence,
            "end": {"dateTime": "2024-11-03T10:00:00Z", "timeZone": "UTC"},
            "recurrence": {
                "pattern": {"type": "daily", "interval": 1},
                "range": {"type": "noEnd"},
            },
        }
    )
    assert "DTSTART;TZID=America/Los_Angeles:20241103T013000" in _ics_text(recurring_second_occurrence)
    assert "DTEND;TZID=America/Los_Angeles:20241103T020000" in _ics_text(recurring_second_occurrence)


def test_fall_back_exception_recurrence_id_and_exdate_stay_local():
    master = _event(
        start={"dateTime": "2024-11-03T09:30:00Z", "timeZone": "UTC"},
        end={"dateTime": "2024-11-03T10:00:00Z", "timeZone": "UTC"},
        originalStartTimeZone="Pacific Standard Time",
        originalEndTimeZone="Pacific Standard Time",
        recurrence={
            "pattern": {"type": "daily", "interval": 1},
            "range": {"type": "noEnd", "recurrenceTimeZone": "Pacific Standard Time"},
        },
    )
    exception = _event(
        id="exception-1",
        subject="Moved",
        start={"dateTime": "2024-11-03T09:30:00Z", "timeZone": "UTC"},
        end={"dateTime": "2024-11-03T10:30:00Z", "timeZone": "UTC"},
        originalStart="2024-11-03T09:30:00Z",
        originalStartTimeZone="UTC",
    )

    data = event_to_ics(
        master,
        exceptions=[exception],
        cancelled=["OID.series-1.2024-11-03"],
    ).decode()
    assert "DTSTART;TZID=America/Los_Angeles:20241103T013000" in data
    assert "DTEND;TZID=America/Los_Angeles:20241103T020000" in data
    assert "RECURRENCE-ID;TZID=America/Los_Angeles:20241103T013000" in data
    assert "EXDATE;TZID=America/Los_Angeles:20241103T013000" in data
    assert "DTSTART:20241103T093000Z" in data


def test_all_day_events_keep_graph_dates_and_exclusive_end():
    value = _event(
        start={"dateTime": "2024-10-01T00:00:00", "timeZone": "Pacific Standard Time"},
        end={"dateTime": "2024-10-04T00:00:00", "timeZone": "Pacific Standard Time"},
        isAllDay=True,
    )
    data = _ics_text(value)
    assert "DTSTART;VALUE=DATE:20241001" in data
    assert "DTEND;VALUE=DATE:20241004" in data


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ({"type": "daily", "interval": 2}, "FREQ=DAILY;INTERVAL=2"),
        (
            {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday", "wednesday"],
                "firstDayOfWeek": "sunday",
            },
            "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,WE;WKST=SU",
        ),
        (
            {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 15},
            "FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=15",
        ),
        (
            {
                "type": "relativeMonthly",
                "interval": 1,
                "daysOfWeek": ["tuesday"],
                "index": "second",
            },
            "FREQ=MONTHLY;INTERVAL=1;BYDAY=TU;BYSETPOS=2",
        ),
        (
            {
                "type": "relativeMonthly",
                "interval": 2,
                "daysOfWeek": ["friday"],
                "index": "last",
            },
            "FREQ=MONTHLY;INTERVAL=2;BYDAY=FR;BYSETPOS=-1",
        ),
        (
            {"type": "absoluteYearly", "interval": 1, "month": 6, "dayOfMonth": 12},
            "FREQ=YEARLY;INTERVAL=1;BYMONTH=6;BYMONTHDAY=12",
        ),
        (
            {
                "type": "relativeYearly",
                "interval": 1,
                "month": 6,
                "daysOfWeek": ["monday"],
                "index": "first",
            },
            "FREQ=YEARLY;INTERVAL=1;BYMONTH=6;BYDAY=MO;BYSETPOS=1",
        ),
    ],
)
def test_recurrence_patterns(pattern, expected):
    data = _ics_text(_event(recurrence={"pattern": pattern, "range": {"type": "noEnd"}}))
    assert _rrule_parts(data) == dict(part.split("=", 1) for part in expected.split(";"))


def test_absolute_month_end_recurrences_roll_forward():
    monthly = _rrule_parts(
        _ics_text(
            _event(
                recurrence={
                    "pattern": {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 31},
                    "range": {"type": "noEnd"},
                }
            )
        )
    )
    assert monthly == {
        "FREQ": "MONTHLY",
        "INTERVAL": "1",
        "BYMONTHDAY": "28,29,30,31",
        "BYSETPOS": "-1",
    }

    yearly = _rrule_parts(
        _ics_text(
            _event(
                recurrence={
                    "pattern": {"type": "absoluteYearly", "interval": 1, "month": 2, "dayOfMonth": 31},
                    "range": {"type": "noEnd"},
                }
            )
        )
    )
    assert yearly == {
        "FREQ": "YEARLY",
        "INTERVAL": "1",
        "BYMONTH": "2",
        "BYMONTHDAY": "28,29,30,31",
        "BYSETPOS": "-1",
    }

    if rrulestr is None:
        return
    occurrences = rrulestr(
        "FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=28,29,30,31;BYSETPOS=-1",
        dtstart=dt.datetime(2024, 1, 31),
    )[:4]
    assert [occurrence.date() for occurrence in occurrences] == [
        dt.date(2024, 1, 31),
        dt.date(2024, 2, 29),
        dt.date(2024, 3, 31),
        dt.date(2024, 4, 30),
    ]


def test_recurrence_count_timed_until_all_day_until_and_no_end():
    numbered = _ics_text(
        _event(
            recurrence={
                "pattern": {"type": "daily", "interval": 1},
                "range": {"type": "numbered", "numberOfOccurrences": 10},
            }
        )
    )
    assert _rrule_parts(numbered) == {"FREQ": "DAILY", "INTERVAL": "1", "COUNT": "10"}

    timed_until = _ics_text(
        _event(
            recurrence={
                "pattern": {"type": "weekly", "daysOfWeek": ["monday"]},
                "range": {
                    "type": "endDate",
                    "endDate": "2024-12-01",
                    "recurrenceTimeZone": "Eastern Standard Time",
                },
            }
        )
    )
    assert _rrule_parts(timed_until)["UNTIL"] == "20241202T045959Z"

    all_day_until = _ics_text(
        _event(
            isAllDay=True,
            recurrence={
                "pattern": {"type": "daily", "interval": 1},
                "range": {"type": "endDate", "endDate": "2024-12-31"},
            },
        )
    )
    assert _rrule_parts(all_day_until)["UNTIL"] == "20241231"

    no_end = _ics_text(
        _event(
            recurrence={
                "pattern": {"type": "daily", "interval": 1},
                "range": {"type": "noEnd"},
            }
        )
    )
    assert _rrule_parts(no_end) == {"FREQ": "DAILY", "INTERVAL": "1"}


def test_moved_exception_and_cancelled_occurrences_are_converted():
    master = _event(
        recurrence={
            "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
            "range": {"type": "noEnd"},
        }
    )
    moved = _event(
        id="exception-1",
        iCalUId="other-uid",
        subject="Moved meeting",
        start={"dateTime": "2024-05-09T18:00:00Z", "timeZone": "UTC"},
        end={"dateTime": "2024-05-09T19:00:00Z", "timeZone": "UTC"},
        originalStart="2024-05-08T16:00:00Z",
    )
    cancelled_exception = _event(
        id="exception-2",
        originalStart="2024-05-29T16:00:00Z",
        isCancelled=True,
    )
    data = event_to_ics(
        master,
        exceptions=[moved, cancelled_exception],
        cancelled=["OID.series.2024-05-15", "OID.series.2024-05-22"],
    ).decode()
    assert "UID:event-uid\r\n" in data
    assert "RECURRENCE-ID;TZID=America/Los_Angeles:20240508T090000" in data
    assert "SUMMARY:Moved meeting" in data
    assert "DTSTART;TZID=America/Los_Angeles:20240509T110000" in data
    assert data.count("EXDATE;TZID=America/Los_Angeles:") == 3
    for day in ("15", "22", "29"):
        assert f"202405{day}T090000" in data


def test_cancelled_occurrence_dates_use_recurrence_timezone():
    master = _event(
        start={"dateTime": "2024-01-16T01:00:00Z", "timeZone": "UTC"},
        end={"dateTime": "2024-01-16T02:00:00Z", "timeZone": "UTC"},
        originalStartTimeZone="Pacific Standard Time",
        originalEndTimeZone="Pacific Standard Time",
        recurrence={
            "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
            "range": {
                "type": "noEnd",
                "recurrenceTimeZone": "Pacific Standard Time",
            },
        },
    )
    same_zone = event_to_ics(master, cancelled=["OID.x.2024-01-22"]).decode()
    assert "DTSTART;TZID=America/Los_Angeles:20240115T170000" in same_zone
    assert "EXDATE;TZID=America/Los_Angeles:20240122T170000" in same_zone

    master["recurrence"]["range"]["recurrenceTimeZone"] = "UTC"
    different_zone = event_to_ics(master, cancelled=["OID.x.2024-01-22"]).decode()
    assert "EXDATE;TZID=America/Los_Angeles:20240121T170000" in different_zone


def test_all_day_exception_recurrence_id_uses_occurrence_date_or_zone_fallback():
    master = _event(
        isAllDay=True,
        start={"dateTime": "2024-05-21T00:00:00", "timeZone": "Tokyo Standard Time"},
        end={"dateTime": "2024-05-22T00:00:00", "timeZone": "Tokyo Standard Time"},
        originalStartTimeZone="Tokyo Standard Time",
        originalEndTimeZone="Tokyo Standard Time",
        recurrence={
            "pattern": {"type": "daily", "interval": 1},
            "range": {"type": "noEnd", "recurrenceTimeZone": "Tokyo Standard Time"},
        },
    )
    exception = _event(
        id="exception-1",
        subject="Changed",
        isAllDay=True,
        start={"dateTime": "2024-05-21T00:00:00", "timeZone": "Tokyo Standard Time"},
        end={"dateTime": "2024-05-22T00:00:00", "timeZone": "Tokyo Standard Time"},
        originalStart="2024-05-20T15:00:00Z",
        occurrenceId="OID.x.2024-05-21",
    )

    with_occurrence_id = event_to_ics(master, exceptions=[exception]).decode()
    assert "RECURRENCE-ID;VALUE=DATE:20240521" in with_occurrence_id

    without_occurrence_id = {key: value for key, value in exception.items() if key != "occurrenceId"}
    fallback = event_to_ics(master, exceptions=[without_occurrence_id]).decode()
    assert "RECURRENCE-ID;VALUE=DATE:20240521" in fallback


def test_event_properties_and_join_link():
    value = _event(
        body={"content": "Agenda\n"},
        organizer={"emailAddress": {"name": "Owner", "address": "owner@example.com"}},
        attendees=[
            {
                "type": "required",
                "emailAddress": {"name": "Required", "address": "required@example.com"},
                "status": {"response": "accepted"},
            },
            {
                "type": "optional",
                "emailAddress": {"name": "Optional", "address": "optional@example.com"},
                "status": {"response": "tentativelyAccepted"},
            },
            {
                "type": "resource",
                "emailAddress": {"name": "Room", "address": "room@example.com"},
                "status": {"response": "declined"},
            },
            {"type": "required", "emailAddress": {"name": "No address"}},
        ],
        showAs="free",
        sensitivity="private",
        isReminderOn=True,
        reminderMinutesBeforeStart=15,
        onlineMeeting={"joinUrl": "https://meet.example.com/join"},
        location={"displayName": "Conference room"},
        categories=["Planning", "Internal"],
        createdDateTime="2024-05-01T10:00:00Z",
    )
    text = _ics_text(value)
    unfolded = text.replace("\r\n ", "")
    assert "ORGANIZER;CN=Owner:mailto:owner@example.com" in text
    assert (
        "ATTENDEE;CN=Required;PARTSTAT=ACCEPTED;ROLE=REQ-PARTICIPANT:mailto:required@example.com"
    ) in unfolded
    assert (
        "ATTENDEE;CN=Optional;PARTSTAT=TENTATIVE;ROLE=OPT-PARTICIPANT:mailto:optional@example.com"
    ) in unfolded
    assert (
        "ATTENDEE;CN=Room;CUTYPE=RESOURCE;PARTSTAT=DECLINED;ROLE=REQ-PARTICIPANT:mailto:room@example.com"
        in unfolded
    )
    assert "TRANSP:TRANSPARENT" in text
    assert "CLASS:PRIVATE" in text
    assert "LOCATION:Conference room" in text
    assert "CATEGORIES:Planning,Internal" in text
    assert "CREATED:20240501T100000Z" in text
    assert "LAST-MODIFIED:20240601T120000Z" in text
    assert "DTSTAMP:20240601T120000Z" in text
    assert "ACTION:DISPLAY" in text
    assert "TRIGGER:-PT15M" in text
    assert "Join: https://meet.example.com/join" in text
    assert text.count("https://meet.example.com/join") == 1

    existing_link = _ics_text(
        _event(
            body={"content": "Join https://meet.example.com/join"},
            onlineMeeting={"joinUrl": "https://meet.example.com/join"},
        )
    )
    assert existing_link.count("https://meet.example.com/join") == 1
    assert "CLASS:CONFIDENTIAL" in _ics_text(_event(sensitivity="confidential"))
    assert "CLASS:PRIVATE" in _ics_text(_event(sensitivity="personal"))
    assert "CLASS:" not in _ics_text(_event(sensitivity="normal"))
    assert "STATUS:CANCELLED" in _ics_text(_event(isCancelled=True))


def test_event_is_deterministic_and_decodes_once_with_graph_uid():
    value = _event()
    first = event_to_ics(value)
    second = event_to_ics(value)
    assert first == second
    decoded = list(_decode_objects(first, "calendars"))
    assert len(decoded) == 1
    assert decoded[0].uid == "event-uid"
