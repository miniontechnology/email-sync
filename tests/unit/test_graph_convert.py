import datetime as dt

import pytest
from icalendar import Calendar

from emailsync.dav.graph_convert import (
    GRAPH_ATTACHMENT_PREFIX,
    _event_body,
    contact_to_vcard,
    event_to_ics,
    graph_attachment_placeholders,
    ics_to_graph_event,
    replace_graph_attachment_placeholders,
)
from emailsync.dav.source import _decode_objects
from emailsync.errors import PermanentError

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


def _ics_event(*lines):
    content = ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", "UID:test-uid", *lines, "END:VEVENT"]
    return ("\r\n".join([*content, "END:VCALENDAR", ""])).encode()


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
            },
            "FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,WE",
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
            "pattern": {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday"],
                "firstDayOfWeek": "sunday",
            },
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


@pytest.mark.parametrize(
    ("lines", "expected_start", "expected_end", "expected_timezone"),
    [
        (
            (
                "DTSTART;TZID=America/New_York:20241101T090000",
                "DTEND;TZID=America/New_York:20241101T100000",
            ),
            "2024-11-01T09:00:00",
            "2024-11-01T10:00:00",
            "Eastern Standard Time",
        ),
        (
            ("DTSTART:20240701T160000Z", "DTEND:20240701T170000Z"),
            "2024-07-01T16:00:00",
            "2024-07-01T17:00:00",
            "UTC",
        ),
        (
            ("DTSTART:20240701T090000", "DTEND:20240701T100000"),
            "2024-07-01T09:00:00",
            "2024-07-01T10:00:00",
            "UTC",
        ),
        (
            (
                "DTSTART;TZID=Eastern Standard Time:20240701T090000",
                "DTEND;TZID=Eastern Standard Time:20240701T100000",
            ),
            "2024-07-01T09:00:00",
            "2024-07-01T10:00:00",
            "Eastern Standard Time",
        ),
    ],
)
def test_ics_to_graph_event_maps_timed_timezones(lines, expected_start, expected_end, expected_timezone):
    body, overrides, exdates, _ = ics_to_graph_event(_ics_event(*lines))

    assert body["start"] == {"dateTime": expected_start, "timeZone": expected_timezone}
    assert body["end"] == {"dateTime": expected_end, "timeZone": expected_timezone}
    assert body["isAllDay"] is False
    assert overrides == []
    assert exdates == []


def test_ics_to_graph_event_keeps_fall_back_fold_one_end_in_utc():
    body, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART;TZID=America/New_York:20261101T003000",
            "DTEND:20261101T063000Z",
        )
    )

    assert body["start"] == {"dateTime": "2026-11-01T00:30:00", "timeZone": "Eastern Standard Time"}
    assert body["end"] == {"dateTime": "2026-11-01T06:30:00", "timeZone": "UTC"}


def test_ics_to_graph_event_uses_utc_for_unmapped_timezone():
    body, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART;TZID=Etc/GMT+5:20240701T090000",
            "DTEND;TZID=Etc/GMT+5:20240701T100000",
        )
    )

    assert body["start"] == {"dateTime": "2024-07-01T14:00:00", "timeZone": "UTC"}
    assert body["end"] == {"dateTime": "2024-07-01T15:00:00", "timeZone": "UTC"}


def test_ics_to_graph_event_maps_all_day_and_duration():
    implicit_end, _, _, _ = ics_to_graph_event(_ics_event("DTSTART;VALUE=DATE:20241001"))
    explicit_end, _, _, _ = ics_to_graph_event(
        _ics_event("DTSTART;VALUE=DATE:20241001", "DTEND;VALUE=DATE:20241004")
    )
    duration_end, _, _, _ = ics_to_graph_event(_ics_event("DTSTART;VALUE=DATE:20241001", "DURATION:P2D"))
    timed_duration, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART;TZID=America/New_York:20241001T090000",
            "DURATION:PT45M",
        )
    )

    assert implicit_end["start"] == {"dateTime": "2024-10-01T00:00:00", "timeZone": "UTC"}
    assert implicit_end["end"] == {"dateTime": "2024-10-02T00:00:00", "timeZone": "UTC"}
    assert explicit_end["end"] == {"dateTime": "2024-10-04T00:00:00", "timeZone": "UTC"}
    assert duration_end["end"] == {"dateTime": "2024-10-03T00:00:00", "timeZone": "UTC"}
    assert implicit_end["isAllDay"] is True
    assert timed_duration["end"] == {
        "dateTime": "2024-10-01T09:45:00",
        "timeZone": "Eastern Standard Time",
    }


def test_ics_to_graph_event_maps_cancelled_details_and_reminders():
    body, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART:20240701T160000Z",
            "DTEND:20240701T170000Z",
            "SUMMARY:Planning",
            "STATUS:CANCELLED",
            "DESCRIPTION:Agenda",
            "ORGANIZER;CN=Jane Doe:mailto:jane@example.test",
            "ATTENDEE;CN=Bob Smith;PARTSTAT=ACCEPTED:mailto:bob@example.test",
            "ATTENDEE;CN=Room;PARTSTAT=NEEDS-ACTION:mailto:room@example.test",
            "TRANSP:TRANSPARENT",
            "CLASS:CONFIDENTIAL",
            "CATEGORIES:Planning,Internal",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "DESCRIPTION:Reminder",
            "TRIGGER:-PT30M",
            "END:VALARM",
        )
    )

    assert body["subject"] == "Canceled: Planning"
    assert body["body"] == {
        "contentType": "text",
        "content": (
            "Agenda\n\nOrganizer: Jane Doe <jane@example.test>\n"
            "Attendees: Bob Smith <bob@example.test> (accepted), "
            "Room <room@example.test> (needs-action)"
        ),
    }
    assert "attendees" not in body
    assert body["showAs"] == "free"
    assert body["sensitivity"] == "confidential"
    assert body["categories"] == ["Planning", "Internal"]
    assert body["isReminderOn"] is True
    assert body["reminderMinutesBeforeStart"] == 30


@pytest.mark.parametrize(
    ("start", "rrule", "expected_pattern", "expected_range"),
    [
        (
            "DTSTART:20240131T090000Z",
            "RRULE:FREQ=DAILY;INTERVAL=2",
            {"type": "daily", "interval": 2},
            {"type": "noEnd", "startDate": "2024-01-31", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240131T090000Z",
            "RRULE:FREQ=DAILY;BYDAY=MO,WE",
            {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday", "wednesday"],
                "firstDayOfWeek": "monday",
            },
            {"type": "noEnd", "startDate": "2024-01-31", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240105T090000Z",
            "RRULE:FREQ=WEEKLY;INTERVAL=2",
            {
                "type": "weekly",
                "interval": 2,
                "daysOfWeek": ["friday"],
                "firstDayOfWeek": "monday",
            },
            {"type": "noEnd", "startDate": "2024-01-05", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240107T090000Z",
            "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO",
            {
                "type": "weekly",
                "interval": 2,
                "daysOfWeek": ["sunday", "monday"],
                "firstDayOfWeek": "monday",
            },
            {"type": "noEnd", "startDate": "2024-01-07", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240101T090000Z",
            "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;WKST=MO",
            {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday", "wednesday"],
                "firstDayOfWeek": "monday",
            },
            {"type": "noEnd", "startDate": "2024-01-01", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240115T090000Z",
            "RRULE:FREQ=MONTHLY;BYMONTHDAY=15",
            {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 15},
            {"type": "noEnd", "startDate": "2024-01-15", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240131T090000Z",
            "RRULE:FREQ=MONTHLY",
            {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 31},
            {"type": "noEnd", "startDate": "2024-01-31", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240131T090000Z",
            "RRULE:FREQ=MONTHLY;BYMONTHDAY=28,29,30,31;BYSETPOS=-1",
            {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 31},
            {"type": "noEnd", "startDate": "2024-01-31", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240126T090000Z",
            "RRULE:FREQ=MONTHLY;BYDAY=-1FR",
            {
                "type": "relativeMonthly",
                "interval": 1,
                "daysOfWeek": ["friday"],
                "index": "last",
            },
            {"type": "noEnd", "startDate": "2024-01-26", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240101T090000Z",
            "RRULE:FREQ=MONTHLY;BYDAY=MO,WE;BYSETPOS=2",
            {
                "type": "relativeMonthly",
                "interval": 1,
                "daysOfWeek": ["monday", "wednesday"],
                "index": "second",
            },
            {"type": "noEnd", "startDate": "2024-01-01", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240512T090000Z",
            "RRULE:FREQ=YEARLY;BYMONTH=6;BYMONTHDAY=12",
            {"type": "absoluteYearly", "interval": 1, "dayOfMonth": 12, "month": 6},
            {"type": "noEnd", "startDate": "2024-05-12", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240512T090000Z",
            "RRULE:FREQ=YEARLY;BYMONTH=5;BYDAY=MO;BYSETPOS=-1",
            {
                "type": "relativeYearly",
                "interval": 1,
                "daysOfWeek": ["monday"],
                "index": "last",
                "month": 5,
            },
            {"type": "noEnd", "startDate": "2024-05-12", "recurrenceTimeZone": "UTC"},
        ),
        (
            "DTSTART:20240701T090000Z",
            "RRULE:FREQ=DAILY;COUNT=5",
            {"type": "daily", "interval": 1},
            {
                "type": "numbered",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "UTC",
                "numberOfOccurrences": 5,
            },
        ),
        (
            "DTSTART;TZID=America/New_York:20240701T090000",
            "RRULE:FREQ=WEEKLY;UNTIL=20241201T000000Z",
            {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday"],
                "firstDayOfWeek": "monday",
            },
            {
                "type": "endDate",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "Eastern Standard Time",
                "endDate": "2024-11-30",
            },
        ),
        (
            "DTSTART;VALUE=DATE:20240101",
            "RRULE:FREQ=DAILY;UNTIL=20241231",
            {"type": "daily", "interval": 1},
            {
                "type": "endDate",
                "startDate": "2024-01-01",
                "recurrenceTimeZone": "UTC",
                "endDate": "2024-12-31",
            },
        ),
    ],
)
def test_ics_to_graph_event_maps_supported_recurrences(start, rrule, expected_pattern, expected_range):
    body, _, _, _ = ics_to_graph_event(_ics_event(start, rrule))

    assert body["recurrence"] == {"pattern": expected_pattern, "range": expected_range}


@pytest.mark.parametrize(
    ("until", "expected_end"),
    (("20270105T140000Z", "2027-01-04"), ("20270105T160000Z", "2027-01-05")),
)
def test_ics_to_graph_event_adjusts_timed_until_to_occurrence_start(until, expected_end):
    body, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART;TZID=America/New_York:20270104T100000",
            f"RRULE:FREQ=DAILY;UNTIL={until}",
        )
    )

    assert body["recurrence"]["range"]["endDate"] == expected_end


@pytest.mark.parametrize("rrule", ("FREQ=YEARLY;BYDAY=MO;BYSETPOS=-1", "FREQ=YEARLY;BYMONTHDAY=15"))
def test_ics_to_graph_event_rejects_yearly_constraints_without_by_month(rrule):
    with pytest.raises(PermanentError, match="Outlook can't represent this repeat rule"):
        ics_to_graph_event(_ics_event("DTSTART:20240512T090000Z", f"RRULE:{rrule}"))


def test_ics_to_graph_event_unconstrained_yearly_uses_dtstart_month_and_day():
    body, _, _, _ = ics_to_graph_event(_ics_event("DTSTART:20240512T090000Z", "RRULE:FREQ=YEARLY"))

    assert body["recurrence"]["pattern"] == {
        "type": "absoluteYearly",
        "interval": 1,
        "dayOfMonth": 12,
        "month": 5,
    }


@pytest.mark.parametrize(
    ("frequency", "month_clause", "start", "month"),
    (
        ("MONTHLY", "", "DTSTART:20240115T090000Z", None),
        ("YEARLY", ";BYMONTH=6", "DTSTART:20240115T090000Z", 6),
    ),
)
@pytest.mark.parametrize("day", (29, 30, 31))
def test_ics_to_graph_event_accepts_clamped_month_end_rules(frequency, month_clause, start, month, day):
    monthdays = ",".join(str(value) for value in range(28, day + 1))
    body, _, _, _ = ics_to_graph_event(
        _ics_event(start, f"RRULE:FREQ={frequency}{month_clause};BYMONTHDAY={monthdays};BYSETPOS=-1")
    )
    pattern = {
        "type": "absoluteYearly" if frequency == "YEARLY" else "absoluteMonthly",
        "interval": 1,
        "dayOfMonth": day,
    }
    if month is not None:
        pattern["month"] = month

    assert body["recurrence"]["pattern"] == pattern


@pytest.mark.parametrize(
    ("frequency", "month_clause", "start", "month"),
    (
        ("MONTHLY", "", "DTSTART:20240115T090000Z", None),
        ("YEARLY", ";BYMONTH=6", "DTSTART:20240115T090000Z", 6),
    ),
)
@pytest.mark.parametrize("day", (29, 30, 31))
def test_ics_to_graph_event_warns_when_short_month_rule_moves_later(
    caplog,
    frequency,
    month_clause,
    start,
    month,
    day,
):
    with caplog.at_level("WARNING"):
        body, _, _, _ = ics_to_graph_event(
            _ics_event(start, f"RRULE:FREQ={frequency}{month_clause};BYMONTHDAY={day}")
        )
    pattern = {
        "type": "absoluteYearly" if frequency == "YEARLY" else "absoluteMonthly",
        "interval": 1,
        "dayOfMonth": day,
    }
    if month is not None:
        pattern["month"] = month

    assert body["recurrence"]["pattern"] == pattern
    assert sum("last day of shorter months" in record.message for record in caplog.records) == 1


@pytest.mark.parametrize(
    "rrule",
    [
        "FREQ=HOURLY",
        "FREQ=MINUTELY",
        "FREQ=SECONDLY",
        "FREQ=YEARLY;BYWEEKNO=1",
        "FREQ=YEARLY;BYYEARDAY=100",
        "FREQ=DAILY;BYHOUR=9",
        "FREQ=DAILY;BYMINUTE=30",
        "FREQ=MONTHLY;BYDAY=5MO",
        "FREQ=MONTHLY;BYMONTHDAY=1,15",
        "FREQ=MONTHLY;BYMONTHDAY=1;BYSETPOS=2",
        "FREQ=MONTHLY;BYDAY=MO;BYSETPOS=5",
        "FREQ=DAILY;INTERVAL=2;BYDAY=MO",
        "FREQ=MONTHLY;BYMONTH=1",
    ],
)
def test_ics_to_graph_event_rejects_unsupported_recurrences(rrule):
    with pytest.raises(PermanentError, match="Outlook can't represent this repeat rule"):
        ics_to_graph_event(_ics_event("DTSTART:20240101T090000Z", f"RRULE:{rrule}"))


def test_ics_to_graph_event_rejects_rdate_and_multiple_rrules():
    with pytest.raises(PermanentError, match="Outlook can't represent this repeat rule"):
        ics_to_graph_event(
            _ics_event(
                "DTSTART:20240101T090000Z",
                "RRULE:FREQ=DAILY",
                "RDATE:20240102T090000Z",
            )
        )
    with pytest.raises(PermanentError, match="Outlook can't represent this repeat rule"):
        ics_to_graph_event(
            _ics_event(
                "DTSTART:20240101T090000Z",
                "RRULE:FREQ=DAILY",
                "RRULE:FREQ=WEEKLY",
            )
        )
    with pytest.raises(PermanentError, match="Outlook can't represent this repeat rule"):
        ics_to_graph_event(
            _ics_event(
                "DTSTART:20240101T090000Z",
                "RRULE:FREQ=DAILY",
                "EXRULE:FREQ=WEEKLY",
            )
        )


def test_ics_to_graph_event_rejects_tasks_and_journals():
    task = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTODO\r\nUID:task\r\n"
        b"DTSTART:20240101T090000Z\r\nEND:VTODO\r\nEND:VCALENDAR\r\n"
    )
    journal = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VJOURNAL\r\nUID:journal\r\n"
        b"DTSTART:20240101T090000Z\r\nEND:VJOURNAL\r\nEND:VCALENDAR\r\n"
    )

    for data in (task, journal):
        with pytest.raises(PermanentError, match="Outlook calendars can't store tasks or journal entries"):
            ics_to_graph_event(data)


@pytest.mark.parametrize(
    "recurrence",
    [
        {
            "pattern": {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday", "wednesday"],
                "firstDayOfWeek": "sunday",
            },
            "range": {
                "type": "noEnd",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "Pacific Standard Time",
            },
        },
        {
            "pattern": {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 31},
            "range": {
                "type": "noEnd",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "Pacific Standard Time",
            },
        },
        {
            "pattern": {
                "type": "relativeYearly",
                "interval": 1,
                "month": 6,
                "daysOfWeek": ["friday"],
                "index": "last",
            },
            "range": {
                "type": "noEnd",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "Pacific Standard Time",
            },
        },
        {
            "pattern": {"type": "daily", "interval": 1},
            "range": {
                "type": "numbered",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "Pacific Standard Time",
                "numberOfOccurrences": 10,
            },
        },
        {
            "pattern": {
                "type": "weekly",
                "interval": 1,
                "daysOfWeek": ["monday"],
                "firstDayOfWeek": "monday",
            },
            "range": {
                "type": "endDate",
                "startDate": "2024-07-01",
                "recurrenceTimeZone": "Pacific Standard Time",
                "endDate": "2024-12-01",
            },
        },
    ],
)
def test_graph_recurrence_round_trips_through_ics(recurrence):
    original = _event(recurrence=recurrence)

    body, _, _, _ = ics_to_graph_event(event_to_ics(original))

    assert body["recurrence"] == recurrence


def test_graph_event_binary_attachments_round_trip():
    original = _event()
    attachment = ("agenda.pdf", "application/pdf", b"pdf bytes")

    data = event_to_ics(original, attachments=[attachment])
    body, overrides, exdates, attachments = ics_to_graph_event(data)

    assert body["subject"] == original["subject"]
    assert overrides == []
    assert exdates == []
    assert attachments == [attachment]


@pytest.mark.parametrize(
    ("parameters", "expected_name", "expected_type"),
    [
        ("X-FILENAME=first.pdf;FILENAME=second.pdf;FMTTYPE=application/pdf", "first.pdf", "application/pdf"),
        ("FILENAME=second.pdf;FMTTYPE=application/pdf", "second.pdf", "application/pdf"),
        ("", "attachment", "application/octet-stream"),
    ],
)
def test_ics_event_attachment_name_and_content_type_fallback(parameters, expected_name, expected_type):
    parameter_text = f";{parameters}" if parameters else ""
    _body, _overrides, _exdates, attachments = ics_to_graph_event(
        _ics_event(
            "DTSTART:20240701T160000Z",
            f"ATTACH;VALUE=BINARY;ENCODING=BASE64{parameter_text}:cGRm",
        )
    )

    assert attachments == [(expected_name, expected_type, b"pdf")]


def test_ics_uri_attachments_are_preserved_in_event_body():
    body, _overrides, _exdates, attachments = ics_to_graph_event(
        _ics_event(
            "DTSTART:20240701T160000Z",
            "ATTACH:https://example.test/agenda.ics",
        )
    )

    assert body["body"]["content"] == "Attachments:\nhttps://example.test/agenda.ics"
    assert attachments == []


def test_graph_attachment_placeholders_are_not_uploaded_or_listed_in_event_body():
    placeholder = "emailsync-graph-attachment:event/attachment"
    data = _ics_event(
        "DTSTART:20240701T160000Z",
        f"ATTACH;VALUE=URI;FMTTYPE=application/pdf;X-FILENAME=agenda.pdf;X-EMAILSYNC-SIZE=3:{placeholder}",
    )
    event = Calendar.from_ical(data).walk("VEVENT")[0]

    body = _event_body(event)[0]
    assert placeholder not in body["body"]["content"]
    with pytest.raises(PermanentError, match="placeholders must be downloaded"):
        ics_to_graph_event(data)


def test_folded_graph_attachment_placeholder_is_detected_and_replaced():
    name = "n" * 56 + ".pdf"
    content_type = "application/" + "x" * 68
    uri = f"{GRAPH_ATTACHMENT_PREFIX}event/attachment"
    data = event_to_ics(
        _event(),
        attachment_placeholders=[(name, content_type, 3, uri)],
    )

    assert GRAPH_ATTACHMENT_PREFIX.encode("ascii") not in data
    assert graph_attachment_placeholders(data) == [(uri, name, content_type, 3)]

    materialized = replace_graph_attachment_placeholders(
        data,
        {uri: (name, content_type, b"abc")},
    )
    assert not graph_attachment_placeholders(materialized)
    assert ics_to_graph_event(materialized)[3] == [(name, content_type, b"abc")]


@pytest.mark.parametrize(
    ("ordinal", "expected"),
    ((1, "first"), (2, "second"), (3, "third"), (4, "fourth"), (-1, "last")),
)
def test_ics_to_graph_accepts_each_relative_monthly_ordinal(ordinal, expected):
    body, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART:20240701T090000Z",
            f"RRULE:FREQ=MONTHLY;BYDAY={ordinal}MO",
        )
    )

    pattern = body["recurrence"]["pattern"]
    assert pattern["type"] == "relativeMonthly"
    assert pattern["daysOfWeek"] == ["monday"]
    assert pattern["index"] == expected


@pytest.mark.parametrize(
    ("position", "expected"),
    ((1, "first"), (2, "second"), (3, "third"), (4, "fourth"), (-1, "last")),
)
def test_ics_to_graph_accepts_each_weekday_set_position(position, expected):
    body, _, _, _ = ics_to_graph_event(
        _ics_event(
            "DTSTART:20240701T090000Z",
            f"RRULE:FREQ=MONTHLY;BYDAY=MO,WE;BYSETPOS={position}",
        )
    )

    pattern = body["recurrence"]["pattern"]
    assert pattern["type"] == "relativeMonthly"
    assert pattern["daysOfWeek"] == ["monday", "wednesday"]
    assert pattern["index"] == expected


def test_ics_to_graph_normalizes_cancelled_override_and_exdate():
    data = (
        b"BEGIN:VCALENDAR\r\n"
        b"VERSION:2.0\r\n"
        b"BEGIN:VEVENT\r\n"
        b"UID:series-uid\r\n"
        b"DTSTART;TZID=America/New_York:20240701T090000\r\n"
        b"DTEND;TZID=America/New_York:20240701T100000\r\n"
        b"RRULE:FREQ=DAILY;COUNT=3\r\n"
        b"EXDATE;TZID=America/New_York:20240703T090000\r\n"
        b"END:VEVENT\r\n"
        b"BEGIN:VEVENT\r\n"
        b"UID:series-uid\r\n"
        b"RECURRENCE-ID;TZID=America/New_York:20240702T090000\r\n"
        b"DTSTART;TZID=America/New_York:20240702T090000\r\n"
        b"DTEND;TZID=America/New_York:20240702T100000\r\n"
        b"STATUS:CANCELLED\r\n"
        b"END:VEVENT\r\n"
        b"END:VCALENDAR\r\n"
    )

    _, overrides, exdates, _ = ics_to_graph_event(data)

    assert overrides == []
    assert exdates == [
        dt.datetime(2024, 7, 2, 13, tzinfo=dt.UTC),
        dt.datetime(2024, 7, 3, 13, tzinfo=dt.UTC),
    ]
