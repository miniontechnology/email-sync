from icalendar import Calendar

from emailsync.dav.vobjects import (
    content_hash,
    ensure_vcard_uid,
    server_scheduled_properties,
    split_ics,
    split_vcards,
    suppress_scheduling,
    vcard_info,
)


def test_suppress_scheduling_adds_client_agent_to_attendee_and_organizer():
    data = (
        b"BEGIN:VEVENT\r\n"
        b"ATTENDEE;CN=Example Person:mailto:person@example.com\r\n"
        b"ORGANIZER:mailto:organizer@example.com\r\n"
        b"END:VEVENT\r\n"
    )

    updated = suppress_scheduling(data)

    assert updated == (
        b"BEGIN:VEVENT\r\n"
        b"ATTENDEE;CN=Example Person;SCHEDULE-AGENT=CLIENT:mailto:person@example.com\r\n"
        b"ORGANIZER;SCHEDULE-AGENT=CLIENT:mailto:organizer@example.com\r\n"
        b"END:VEVENT\r\n"
    )


def test_suppress_scheduling_replaces_agent_and_removes_force_send():
    data = "ATTENDEE;SCHEDULE-AGENT=SERVER;SCHEDULE-FORCE-SEND=REQUEST:mailto:person@example.com\r\n"

    assert suppress_scheduling(data) == "ATTENDEE;SCHEDULE-AGENT=CLIENT:mailto:person@example.com\r\n"


def test_suppress_scheduling_preserves_quoted_colon_and_value():
    data = 'ATTENDEE;CN="Doe: John":mailto:john:doe@example.com\r\n'

    assert suppress_scheduling(data) == (
        'ATTENDEE;CN="Doe: John";SCHEDULE-AGENT=CLIENT:mailto:john:doe@example.com\r\n'
    )


def test_suppress_scheduling_unfolds_parameters_before_updating():
    data = 'ATTENDEE;CN="Doe:\r\n John":mailto:j@example.org\r\n'

    assert suppress_scheduling(data) == (
        'ATTENDEE;CN="Doe:John";SCHEDULE-AGENT=CLIENT:mailto:j@example.org\r\n'
    )


def test_suppress_scheduling_refolds_long_multibyte_line_by_octets():
    data = f'ATTENDEE;CN="{"é" * 45}":mailto:person@example.com'

    updated = suppress_scheduling(data)
    physical_lines = updated.split("\r\n")

    assert all(len(line.encode("utf-8")) <= 75 for line in physical_lines)
    assert "".join(line[1:] if index else line for index, line in enumerate(physical_lines)) == (
        f'ATTENDEE;CN="{"é" * 45}";SCHEDULE-AGENT=CLIENT:mailto:person@example.com'
    )


def test_suppress_scheduling_matches_lowercase_but_not_extended_property_names():
    data = "attendee:mailto:lower@example.com\nX-ATTENDEE:mailto:other@example.com\n"

    assert suppress_scheduling(data) == (
        "attendee;SCHEDULE-AGENT=CLIENT:mailto:lower@example.com\nX-ATTENDEE:mailto:other@example.com\n"
    )


def test_suppress_scheduling_without_target_properties_returns_same_object():
    raw = b"BEGIN:VCALENDAR\r\nX-ATTENDEE:mailto:other@example.com\r\nEND:VCALENDAR\r\n"
    text = "BEGIN:VCALENDAR\nSUMMARY:No invite\nEND:VCALENDAR\n"

    assert suppress_scheduling(raw) is raw
    assert suppress_scheduling(text) is text


def test_suppress_scheduling_preserves_input_type_and_lf_endings():
    text = "ATTENDEE:mailto:person@example.com\n"
    raw = b"ORGANIZER:mailto:organizer@example.com\n"

    updated_text = suppress_scheduling(text)
    updated_raw = suppress_scheduling(raw)

    assert isinstance(updated_text, str)
    assert isinstance(updated_raw, bytes)
    assert updated_text == "ATTENDEE;SCHEDULE-AGENT=CLIENT:mailto:person@example.com\n"
    assert updated_raw == b"ORGANIZER;SCHEDULE-AGENT=CLIENT:mailto:organizer@example.com\n"
    assert "\r" not in updated_text
    assert b"\r" not in updated_raw


def test_server_scheduled_properties_normalizes_addresses_and_filters_agents():
    data = (
        "ATTENDEE:MAILTO: Bob@Example.org \r\n"
        "ORGANIZER:mailto:Organizer@Example.org\r\n"
        "ATTENDEE;SCHEDULE-AGENT=CLIENT:mailto:client@example.org\r\n"
        "ORGANIZER;SCHEDULE-AGENT=none:mailto:none@example.org\r\n"
        "X-ATTENDEE:mailto:ignored@example.org\r\n"
    )

    assert server_scheduled_properties(data) == frozenset(
        {("ATTENDEE", "bob@example.org"), ("ORGANIZER", "organizer@example.org")}
    )


def test_server_scheduled_properties_unfolds_agent_parameters():
    data = (
        'ATTENDEE;CN="Doe: John";SCHEDULE-AGENT=\r\n SERVER:MAILTO:person@example.com\r\n'
        "ORGANIZER;SCHEDULE-AGENT=CLIENT:mailto:organizer@example.com\r\n"
    )

    assert server_scheduled_properties(data) == frozenset({("ATTENDEE", "person@example.com")})


def test_suppress_scheduling_keeps_selected_lines_byte_for_byte():
    data = (
        b'ATTENDEE;CN="Bob, Smith";SCHEDULE-AGENT=SERVER:\r\n'
        b" mailto:Bob@Example.org\r\n"
        b"ATTENDEE;CN=Carol:mailto:Carol@example.org\r\n"
        b"ORGANIZER:mailto:organizer@example.org\r\n"
    )
    only_kept = b"ATTENDEE;SCHEDULE-AGENT=SERVER:mailto:Bob@Example.org\r\n"
    keep = frozenset({("ATTENDEE", "bob@example.org")})

    assert suppress_scheduling(only_kept, keep) is only_kept
    assert suppress_scheduling(data, keep) == (
        b'ATTENDEE;CN="Bob, Smith";SCHEDULE-AGENT=SERVER:\r\n'
        b" mailto:Bob@Example.org\r\n"
        b"ATTENDEE;CN=Carol;SCHEDULE-AGENT=CLIENT:mailto:Carol@example.org\r\n"
        b"ORGANIZER;SCHEDULE-AGENT=CLIENT:mailto:organizer@example.org\r\n"
    )


def test_split_vcards_unfolds_and_parses_properties():
    cards = split_vcards(
        "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Example Person\r\n"
        "EMAIL;TYPE=HOME:person@example.com\r\nNOTE:long\r\n folded\r\nEND:VCARD\r\n"
    )
    assert len(cards) == 1
    assert "NOTE:longfolded" in cards[0]
    assert vcard_info(cards[0]) == (None, "Example Person", ["person@example.com"])


def test_generated_vcard_uid_is_deterministic():
    card = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Example\r\nEND:VCARD\r\n"
    uid, updated = ensure_vcard_uid(card)
    assert uid.startswith("email-sync-")
    assert ensure_vcard_uid(card) == (uid, updated)
    assert vcard_info(updated)[0] == uid


def test_content_hash_ignores_volatile_properties():
    original = (
        b"BEGIN:VCARD\r\nVERSION:3.0\r\nPRODID:first\r\nDTSTAMP:20240101T000000Z\r\n"
        b"REV:20240101T000000Z\r\nFN:Example Person\r\nEND:VCARD\r\n"
    )
    changed_metadata = (
        b"BEGIN:VCARD\r\nVERSION:3.0\r\nPRODID:second\r\nDTSTAMP:20250101T000000Z\r\n"
        b"REV:20250101T000000Z\r\nFN:Example Person\r\nEND:VCARD\r\n"
    )

    assert content_hash(original) == content_hash(changed_metadata)


def test_content_hash_changes_for_contact_name_and_event_summary():
    contact = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Example Person\r\nEND:VCARD\r\n"
    event = b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"

    assert content_hash(contact) != content_hash(contact.replace(b"Example Person", b"Changed Person"))
    assert content_hash(event) != content_hash(event.replace(b"Planning", b"Planning changed"))


def test_split_ics_groups_recurrence_and_keeps_only_referenced_timezone():
    text = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//tests//EN
BEGIN:VTIMEZONE
TZID:Europe/Paris
BEGIN:STANDARD
DTSTART:19701025T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
TZNAME:CET
END:STANDARD
END:VTIMEZONE
BEGIN:VTIMEZONE
TZID:America/New_York
BEGIN:STANDARD
DTSTART:19701101T020000
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
TZNAME:EST
END:STANDARD
END:VTIMEZONE
BEGIN:VEVENT
UID:series-1
SUMMARY:Planning
DTSTART;TZID=Europe/Paris:20240101T100000
END:VEVENT
BEGIN:VEVENT
UID:series-1
RECURRENCE-ID;TZID=Europe/Paris:20240108T100000
SUMMARY:Planning moved
DTSTART;TZID=America/New_York:20240108T110000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Generated
DTSTART:20240201T100000Z
END:VEVENT
END:VCALENDAR
"""
    objects = split_ics(text)
    assert len(objects) == 2
    groups = {uid: Calendar.from_ical(data) for uid, data in objects}
    series = groups["series-1"]
    assert len([c for c in series.subcomponents if c.name == "VEVENT"]) == 2
    zones = [c for c in series.subcomponents if c.name == "VTIMEZONE"]
    assert [str(c.get("tzid")) for c in zones] == ["America/New_York", "Europe/Paris"]
    assert split_ics(text) == objects
    generated_uid, generated = next((uid, cal) for uid, cal in groups.items() if uid != "series-1")
    assert generated_uid.startswith("email-sync-")
    assert str(next(c for c in generated.subcomponents if c.name == "VEVENT").get("uid")) == generated_uid
