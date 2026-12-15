import base64
import datetime as dt
from io import BytesIO
from types import SimpleNamespace

import pytest
from exchangelib import EWSDate, EWSDateTime, EWSTimeZone, HTMLBody
from exchangelib.attachments import FileAttachment
from exchangelib.errors import ErrorIrresolvableConflict
from exchangelib.items import NEVER_OVERWRITE, SEND_TO_NONE
from exchangelib.recurrence import (
    AbsoluteMonthlyPattern,
    AbsoluteYearlyPattern,
    DailyPattern,
    EndDatePattern,
    NoEndPattern,
    NumberedPattern,
    Recurrence,
    RelativeMonthlyPattern,
    RelativeYearlyPattern,
    WeeklyPattern,
)
from exchangelib.version import EXCHANGE_2013
from PIL import Image
from starlette.datastructures import FormData

from emailsync.dav import ews_dest
from emailsync.dav.ews_convert import (
    ews_contact_to_graph,
    ews_event_to_graph,
    graph_contact_to_ews,
    graph_event_to_ews,
)
from emailsync.dav.ews_dest import EwsCalendarsDestination, EwsContactsDestination
from emailsync.dav.ews_source import EwsDavSource
from emailsync.dav.graph_convert import (
    contact_to_vcard,
    event_to_ics,
    ics_to_graph_event,
    vcard_to_graph_contact,
)
from emailsync.dav.pipeline import _make_dest
from emailsync.errors import PermanentError
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import _endpoint_from_form


class FakeQuery:
    def __init__(self, items):
        self.items = list(items)
        self.fields = ()

    def only(self, *fields):
        self.fields = fields
        return self

    def __iter__(self):
        return iter(self.items)


class FakeRoot:
    def __init__(self):
        self.id = "root"
        self.account = None
        self.folders = []

    def walk(self):
        return list(self.folders)

    @property
    def children(self):
        return [
            folder
            for folder in self.folders
            if getattr(getattr(folder, "parent_folder_id", None), "id", None) == self.id
        ]


class FakeFolder:
    def __init__(
        self,
        folder_id,
        name,
        *,
        account,
        parent=None,
        folder_class="IPF.Contact",
        items=(),
    ):
        self.id = folder_id
        self.name = name
        self.account = account
        self.parent = parent
        self.parent_folder_id = SimpleNamespace(id=parent.id if parent else "root")
        self.folder_class = folder_class
        self.items = list(items)
        self.occurrences = []
        self.save_calls = []
        self.view_calls = []

    def all(self):
        self.query = FakeQuery(self.items)
        return self.query

    @property
    def children(self):
        return [
            folder
            for folder in self.account.msg_folder_root.folders
            if getattr(getattr(folder, "parent_folder_id", None), "id", None) == self.id
        ]

    def save(self):
        self.save_calls.append(True)
        if not self.id:
            self.id = self.account.new_folder_id()
        if self not in self.account.msg_folder_root.folders:
            self.account.msg_folder_root.folders.append(self)

    def view(self, start, end):
        self.view_calls.append((start, end))
        return list(self.occurrences)


class FakeAccount:
    def __init__(self):
        self.msg_folder_root = FakeRoot()
        self.msg_folder_root.account = self
        self.root = self.msg_folder_root
        self.version = SimpleNamespace(build=EXCHANGE_2013)
        self.items = {}
        self.item_id = 0
        self.folder_id = 0
        self.contacts = FakeFolder(
            "contacts",
            "Contacts",
            account=self,
            folder_class="IPF.Contact",
        )
        self.calendar = FakeFolder(
            "calendar",
            "Calendar",
            account=self,
            folder_class="IPF.Appointment",
        )
        self.msg_folder_root.folders.extend((self.contacts, self.calendar))

    def new_folder_id(self):
        self.folder_id += 1
        return f"folder-{self.folder_id}"

    def new_item_id(self):
        self.item_id += 1
        return f"item-{self.item_id}"

    def fetch(self, ids, only_fields=None):
        result = []
        for value in ids:
            item_id = value[0] if isinstance(value, tuple) else value
            if item_id in self.items:
                result.append(self.items[item_id])
        return result


class FakeContacts(FakeFolder):
    def __new__(cls, account=None, parent=None, name=None):
        if parent is None:
            return account.contacts
        return super().__new__(cls)

    def __init__(self, account=None, parent=None, name=None):
        if parent is not None:
            FakeFolder.__init__(
                self,
                None,
                name,
                account=account or parent.account,
                parent=parent,
                folder_class="IPF.Contact",
            )

    @staticmethod
    def resolve(account, folder):
        return account.contacts

    @staticmethod
    def get_distinguished(root):
        return root.account.contacts


class FakeCalendarFolder(FakeFolder):
    def __new__(cls, account=None, parent=None, name=None):
        if parent is None:
            return account.calendar
        return super().__new__(cls)

    def __init__(self, account=None, parent=None, name=None):
        if parent is not None:
            FakeFolder.__init__(
                self,
                None,
                name,
                account=account or parent.account,
                parent=parent,
                folder_class="IPF.Appointment",
            )

    @staticmethod
    def resolve(account, folder):
        return account.calendar

    @staticmethod
    def get_distinguished(root):
        return root.account.calendar


class FakeItem:
    next_save_error = None
    next_delete_error = None
    instances = []

    def __init__(self, account=None, folder=None, id=None, changekey=None, **fields):
        self.account = account
        self.folder = folder
        self.id = id
        self.changekey = changekey
        self.save_calls = []
        self.save_markers = []
        self.save_change_keys = []
        self.delete_calls = []
        self.attachments = []
        self.refresh_calls = 0
        self.__dict__.update(fields)
        type(self).instances.append(self)

    def recurring_master(self):
        return FakeItem(
            account=self.account,
            folder=self.folder,
            id=getattr(self, "master_id", None),
            type="RecurringMaster",
        )

    def refresh(self):
        self.refresh_calls += 1
        return self

    def save(self, **kwargs):
        self.save_calls.append(kwargs)
        self.save_markers.append(getattr(self, "ews_emailsync_pending", None))
        error, type(self).next_save_error = type(self).next_save_error, None
        if error is not None:
            raise error
        if not self.id:
            self.id = self.account.new_item_id()
        self.changekey = self.changekey or f"ck-{self.id}"
        self.save_change_keys.append(self.changekey)
        existing = self.account.items.get(self.id)
        if (
            existing is not None
            and "update_fields" in kwargs
            and "attachments" not in kwargs["update_fields"]
        ):
            self.attachments = list(existing.attachments)
        self.account.items[self.id] = self
        if self.folder is not None:
            self.folder.items = [item for item in self.folder.items if item.id != self.id or item is self]
            if self not in self.folder.items:
                self.folder.items.append(self)

    def delete(self, **kwargs):
        self.delete_calls.append(kwargs)
        error, type(self).next_delete_error = type(self).next_delete_error, None
        if error is not None:
            raise error
        folders = [self.folder] if self.folder is not None else list(self.account.msg_folder_root.folders)
        for folder in folders:
            folder.items = [item for item in folder.items if item.id != self.id]
        self.account.items.pop(self.id, None)

    def attach(self, attachment):
        self.attachments.append(attachment)

    def detach(self, attachments):
        self.attachments = [item for item in self.attachments if item not in attachments]


class FakeReader:
    def __init__(self, *_args, **_kwargs):
        pass

    def _calendar_item(self, event):
        return SimpleNamespace(
            uid="",
            ref=event.id,
            etag=getattr(event, "changekey", None),
            data=b"event",
        )


def _patch_folders(monkeypatch):
    monkeypatch.setattr(ews_dest, "Contacts", FakeContacts)
    monkeypatch.setattr(ews_dest, "Calendar", FakeCalendarFolder)


def _destination(cls, account, monkeypatch):
    _patch_folders(monkeypatch)
    destination = cls(Endpoint("ews"), "contacts" if cls is EwsContactsDestination else "calendars")
    destination.account = account
    destination.refresh_folders()
    return destination


def _simple_ics(uid="event-uid", summary="Planning"):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nDTSTART:20250402T080000Z\r\nDTEND:20250402T090000Z\r\n"
        f"SUMMARY:{summary}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


def _event_body(**overrides):
    body = {
        "subject": "Planning",
        "body": {"contentType": "text", "content": "Details"},
        "start": {"dateTime": "2025-04-02T10:00:00", "timeZone": "W. Europe Standard Time"},
        "end": {"dateTime": "2025-04-02T11:00:00", "timeZone": "W. Europe Standard Time"},
        "isAllDay": False,
        "location": {"displayName": "Room 1"},
        "categories": ["Work"],
        "showAs": "tentative",
        "sensitivity": "private",
        "isReminderOn": True,
        "reminderMinutesBeforeStart": 15,
        "iCalUId": "event-uid",
    }
    body.update(overrides)
    return body


def _ews_event(**overrides):
    values = {
        "id": "event-1",
        "changekey": "ck-event-1",
        "type": "Single",
        "uid": "event-uid",
        "subject": "Planning",
        "body": "Details",
        "start": EWSDateTime(2025, 4, 2, 10, tzinfo=EWSTimeZone("Europe/Berlin")),
        "end": EWSDateTime(2025, 4, 2, 11, tzinfo=EWSTimeZone("Europe/Berlin")),
        "_start_timezone": EWSTimeZone("Europe/Berlin"),
        "_end_timezone": EWSTimeZone("Europe/Berlin"),
        "is_all_day": False,
        "location": "Room 1",
        "categories": ["Work"],
        "sensitivity": "Private",
        "legacy_free_busy_status": "Tentative",
        "reminder_is_set": True,
        "reminder_minutes_before_start": 15,
        "organizer": None,
        "required_attendees": [],
        "optional_attendees": [],
        "resources": [],
        "modified_occurrences": [],
        "deleted_occurrences": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_contact_vcard_graph_ews_round_trip_fields():
    vcard = (
        b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:contact-uid\r\nFN:Jane Doe\r\n"
        b"N:Doe;Jane;Anne;Dr.;III\r\nORG:Example Corp;Research\r\n"
        b"EMAIL;TYPE=INTERNET:jane@example.test\r\nTEL;TYPE=WORK,VOICE:+1-555-0101\r\n"
        b"ADR;TYPE=WORK:;;1 Main St;Berlin;BE;10115;Germany\r\nEND:VCARD\r\n"
    )
    graph_contact = vcard_to_graph_contact(vcard)
    fields = graph_contact_to_ews(graph_contact)
    mapped = ews_contact_to_graph(
        SimpleNamespace(
            id="contact-1",
            changekey="ck-contact-1",
            complete_name=None,
            **fields,
        )
    )
    result = contact_to_vcard(mapped)

    assert fields["display_name"] == "Jane Doe"
    assert mapped["emailAddresses"][0]["address"] == "jane@example.test"
    assert mapped["businessPhones"] == ["+1-555-0101"]
    assert "1 Main St" in result
    assert "Berlin" in result


def test_contact_name_fallbacks_and_missing_name():
    assert graph_contact_to_ews({"givenName": "Ada", "surname": "Lovelace"})["display_name"] == "Ada Lovelace"
    assert (
        graph_contact_to_ews({"emailAddresses": [{"address": "ada@example.test"}]})["display_name"]
        == "ada@example.test"
    )
    with pytest.raises(PermanentError, match="display name or email"):
        graph_contact_to_ews({})
    with pytest.raises(PermanentError, match="display name or email"):
        graph_contact_to_ews({"companyName": "Acme"})


def test_contact_write_stores_uid_and_uses_changekey_for_updates(monkeypatch):
    monkeypatch.setattr(ews_dest, "Contact", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsContactsDestination, account, monkeypatch)
    vcard = (
        b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:source-contact\r\nFN:Jane Doe\r\n"
        b"EMAIL:jane@example.test\r\nEND:VCARD\r\n"
    )

    ref = destination.put(destination.collections[0], "contact.vcf", vcard)
    assert account.items[ref].ews_emailsync_uid == "source-contact"
    assert destination.update(destination.collections[0], ref, "etag", vcard)
    assert account.items[ref].ews_emailsync_uid == "source-contact"
    assert account.items[ref].save_calls[0]["conflict_resolution"] is NEVER_OVERWRITE
    assert account.items[ref].save_calls[0]["update_fields"][-1] == "ews_emailsync_uid"


def test_event_ics_graph_ews_round_trip_and_all_day_end():
    ics = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event-uid\r\n"
        b"DTSTART;TZID=Europe/Berlin:20250402T100000\r\n"
        b"DTEND;TZID=Europe/Berlin:20250402T110000\r\nSUMMARY:Planning\r\n"
        b"LOCATION:Room 1\r\nDESCRIPTION:Details\r\nCATEGORIES:Work\r\n"
        b"CLASS:PRIVATE\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\n"
        b"END:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    body, _overrides, _exdates, _attachments = ics_to_graph_event(ics)
    body["iCalUId"] = "event-uid"
    fields = graph_event_to_ews(body)
    mapped = ews_event_to_graph(
        _ews_event(
            **fields,
            id="event-1",
            changekey="ck-event-1",
            type="Single",
            modified_occurrences=[],
            deleted_occurrences=[],
        ),
        exceptions=[],
        cancelled_dates=[],
    )
    result = event_to_ics(mapped)
    assert fields["uid"] == "event-uid"
    assert fields["start"].tzinfo.ms_id == "W. Europe Standard Time"
    assert fields["subject"] == "Planning"
    assert fields["location"] == "Room 1"
    assert fields["categories"] == ["Work"]
    assert fields["legacy_free_busy_status"] == "Busy"
    assert fields["sensitivity"] == "Private"
    assert fields["reminder_is_set"] is True
    assert fields["reminder_minutes_before_start"] == 15
    assert fields["is_response_requested"] is False
    assert "required_attendees" not in fields
    assert "optional_attendees" not in fields
    assert mapped["iCalUId"] == "event-uid"
    result_bytes = result.encode() if isinstance(result, str) else result
    assert b"SUMMARY:Planning" in result_bytes
    assert b"LOCATION:Room 1" in result_bytes
    assert b"Details" in result_bytes

    all_day = _event_body(
        isAllDay=True,
        start={"dateTime": "2025-04-02", "timeZone": "UTC"},
        end={"dateTime": "2025-04-03", "timeZone": "UTC"},
    )
    all_day_fields = graph_event_to_ews(all_day)
    assert all_day_fields["start"] == EWSDate.from_date(dt.date(2025, 4, 2))
    assert all_day_fields["end"] == EWSDate.from_date(dt.date(2025, 4, 2))
    all_day_graph = ews_event_to_graph(
        _ews_event(
            start=all_day_fields["start"],
            end=all_day_fields["end"],
            _start_timezone=None,
            _end_timezone=None,
            is_all_day=True,
        ),
        exceptions=[],
        cancelled_dates=[],
    )
    all_day_ics = event_to_ics(all_day_graph)
    all_day_bytes = all_day_ics.encode() if isinstance(all_day_ics, str) else all_day_ics
    assert b"DTSTART;VALUE=DATE:20250402" in all_day_bytes
    assert b"DTEND;VALUE=DATE:20250403" in all_day_bytes


@pytest.mark.parametrize(
    ("pattern", "pattern_class"),
    [
        ({"type": "daily", "interval": 2}, DailyPattern),
        (
            {"type": "weekly", "interval": 2, "daysOfWeek": ["Monday", "Friday"]},
            WeeklyPattern,
        ),
        ({"type": "absoluteMonthly", "interval": 2, "dayOfMonth": 15}, AbsoluteMonthlyPattern),
        (
            {
                "type": "relativeMonthly",
                "interval": 2,
                "daysOfWeek": ["Monday"],
                "index": "first",
            },
            RelativeMonthlyPattern,
        ),
        (
            {"type": "absoluteYearly", "interval": 1, "dayOfMonth": 15, "month": 4},
            AbsoluteYearlyPattern,
        ),
        (
            {
                "type": "relativeYearly",
                "interval": 1,
                "daysOfWeek": ["Monday"],
                "index": "last",
                "month": 4,
            },
            RelativeYearlyPattern,
        ),
    ],
)
@pytest.mark.parametrize(
    ("range_type", "range_fields", "boundary_class"),
    [
        ("noEnd", {}, NoEndPattern),
        ("endDate", {"endDate": "2025-12-31"}, EndDatePattern),
        ("numbered", {"numberOfOccurrences": 7}, NumberedPattern),
    ],
)
def test_all_graph_recurrence_patterns_and_ranges_map_to_ews(
    pattern, pattern_class, range_type, range_fields, boundary_class
):
    body = _event_body(
        recurrence={
            "pattern": pattern,
            "range": {"type": range_type, "startDate": "2025-01-01", **range_fields},
        }
    )

    recurrence = graph_event_to_ews(body)["recurrence"]

    assert isinstance(recurrence, Recurrence)
    assert isinstance(recurrence.pattern, pattern_class)
    assert isinstance(recurrence.boundary, boundary_class)


def test_recurrence_rejects_unrepresentable_graph_pattern():
    body = _event_body(
        recurrence={
            "pattern": {"type": "absoluteYearly", "interval": 2, "dayOfMonth": 1, "month": 1},
            "range": {"type": "noEnd", "startDate": "2025-01-01"},
        }
    )
    with pytest.raises(PermanentError, match="interval of one year"):
        graph_event_to_ews(body)


@pytest.mark.parametrize(
    ("zone_name", "expected_ms_id"),
    [
        ("W. Europe Standard Time", "W. Europe Standard Time"),
        ("Europe/Berlin", "W. Europe Standard Time"),
        ("missing/zone", "UTC"),
    ],
)
def test_event_timezone_mapping(zone_name, expected_ms_id):
    fields = graph_event_to_ews(
        _event_body(
            start={"dateTime": "2025-04-02T10:00:00", "timeZone": zone_name},
            end={"dateTime": "2025-04-02T11:00:00", "timeZone": zone_name},
        )
    )
    assert fields["_start_timezone"].ms_id == expected_ms_id
    assert fields["_end_timezone"].ms_id == expected_ms_id


def test_event_html_body_uses_ews_html_body():
    fields = graph_event_to_ews(_event_body(body={"contentType": "html", "content": "<p>Details</p>"}))

    assert isinstance(fields["body"], HTMLBody)


def test_destination_collections_match_source_and_create_nested_folders(monkeypatch):
    account = FakeAccount()
    nested = FakeFolder(
        "contact-child",
        "Address book",
        account=account,
        parent=account.contacts,
        folder_class="IPF.Contact",
    )
    account.msg_folder_root.folders.append(nested)
    destination = _destination(EwsContactsDestination, account, monkeypatch)
    source = EwsDavSource(Endpoint("ews"), "contacts")
    source.account = account

    assert {item["displayname"] for item in destination.collections} == {
        scope.name for scope in source.scopes()
    }
    existing = destination.create_collection("contacts › ADDRESS BOOK")
    assert existing["folder_id"] == "contact-child"

    root_work = destination.create_collection("Work")
    assert root_work["displayname"] == "Work"
    assert root_work["folder"].parent is account.msg_folder_root
    assert destination.create_collection("Work")["folder_id"] == root_work["folder_id"]

    contacts_work = destination.create_collection("Contacts › Work")
    assert contacts_work["displayname"] == "Contacts › Work"
    assert contacts_work["folder"].parent is account.contacts
    assert destination.create_collection("Contacts › Work")["folder_id"] == contacts_work["folder_id"]

    created = destination.create_collection("New book › Projects")
    assert created["displayname"] == "New book › Projects"
    assert created["folder"].parent is not None
    assert created["folder"].parent.name == "New book"
    assert created["folder"].parent.parent is account.msg_folder_root

    destination.refresh_folders()
    assert (
        next(item for item in destination.collections if item["displayname"] == "Work")["folder_id"]
        == (root_work["folder_id"])
    )
    assert (
        next(item for item in destination.collections if item["displayname"] == "Contacts › Work")[
            "folder_id"
        ]
        == contacts_work["folder_id"]
    )


def test_calendar_collection_creation_descends_through_existing_mail_folder(monkeypatch):
    account = FakeAccount()
    inbox = FakeFolder(
        "mail-inbox",
        "Inbox",
        account=account,
        parent=account.msg_folder_root,
        folder_class="IPF.Note",
    )
    account.msg_folder_root.folders.append(inbox)
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)

    collection = destination.create_collection("Inbox › Team Calendar")

    assert collection["displayname"] == "Inbox › Team Calendar"
    assert collection["folder"].parent is inbox
    assert not any(
        folder.name.casefold() == "inbox"
        and folder.folder_class.casefold().startswith("ipf.appointment")
        and folder.parent is account.msg_folder_root
        for folder in account.msg_folder_root.folders
    )


def test_calendar_collection_creation_rejects_mail_folder_leaf_collision(monkeypatch):
    account = FakeAccount()
    mail_folder = FakeFolder(
        "mail-team",
        "Team",
        account=account,
        parent=account.msg_folder_root,
        folder_class="IPF.Note",
    )
    account.msg_folder_root.folders.append(mail_folder)
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)

    with pytest.raises(
        PermanentError,
        match="An Exchange folder named 'Team' that isn't a calendar already exists in the mailbox root",
    ):
        destination.create_collection("Team")

    assert not any(
        folder.name.casefold() == "team" and folder.folder_class.casefold().startswith("ipf.appointment")
        for folder in account.msg_folder_root.folders
    )


def test_contact_items_skip_non_contacts_with_one_warning(monkeypatch, caplog):
    class FakeContact(FakeItem):
        pass

    monkeypatch.setattr(ews_dest, "Contact", FakeContact)
    account = FakeAccount()
    contact = FakeContact(
        account=account,
        folder=account.contacts,
        id="contact-1",
        changekey="ck-1",
        display_name="Ada Lovelace",
        email_addresses={},
        phone_numbers={},
        physical_addresses={},
        im_addresses={},
        categories=[],
    )
    account.contacts.items.extend((contact, object()))
    destination = _destination(EwsContactsDestination, account, monkeypatch)

    items = destination.items(destination.collections[0])

    assert len(items) == 1
    assert any("Skipping 1 non-contact item(s)" in record.message for record in caplog.records)


def test_contact_photo_png_is_uploaded_as_jpeg(monkeypatch):
    monkeypatch.setattr(ews_dest, "Contact", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsContactsDestination, account, monkeypatch)
    output = BytesIO()
    Image.new("RGBA", (2, 2), (20, 30, 40, 128)).save(output, format="PNG")
    photo = base64.b64encode(output.getvalue()).decode()
    vcard = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:photo-uid\r\nFN:Photo Contact\r\n"
        f"PHOTO;ENCODING=b;TYPE=PNG:{photo}\r\nEND:VCARD\r\n"
    ).encode()

    ref = destination.put(destination.collections[0], "photo.vcf", vcard)

    item = account.items[ref]
    [attachment] = item.attachments
    assert attachment.is_contact_photo is True
    assert attachment.content_type == "image/jpeg"
    assert attachment.content.startswith(b"\xff\xd8")


def test_contact_photo_attach_failure_does_not_fail_contact_write(monkeypatch, caplog):
    monkeypatch.setattr(ews_dest, "Contact", FakeItem)
    monkeypatch.setattr(ews_dest, "Image", Image)
    account = FakeAccount()
    destination = _destination(EwsContactsDestination, account, monkeypatch)

    def fail_attach(_item, _attachment):
        raise RuntimeError("photo attach failed")

    monkeypatch.setattr(FakeItem, "attach", fail_attach)
    output = BytesIO()
    Image.new("RGB", (2, 2), (20, 30, 40)).save(output, format="PNG")
    photo = base64.b64encode(output.getvalue()).decode()
    vcard = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:photo-failure-uid\r\nFN:Photo Contact\r\n"
        f"PHOTO;ENCODING=b;TYPE=PNG:{photo}\r\nEND:VCARD\r\n"
    ).encode()

    ref = destination.put(destination.collections[0], "photo.vcf", vcard)

    assert ref in account.items
    assert any(f"contact {ref}" in record.message for record in caplog.records)


def test_calendar_saves_and_deletes_never_send_meeting_messages(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    collection = destination.collections[0]

    ref = destination.put(collection, "event.ics", _simple_ics())
    assert len(account.items[ref].save_calls) == 1
    assert account.items[ref].save_calls[0]["send_meeting_invitations"] is SEND_TO_NONE
    destination._event_types[ref] = "Single"
    assert destination.update(collection, ref, "ck", _simple_ics(summary="Changed"))
    update_call = account.items[ref].save_calls[-1]
    assert update_call["send_meeting_invitations"] is SEND_TO_NONE
    assert update_call["conflict_resolution"] is NEVER_OVERWRITE
    assert destination.delete(ref, "ck")
    assert FakeItem.instances[-1].delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE
    assert account.items.get(ref) is None


def test_calendar_update_unknown_type_recreates_item(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    collection = destination.collections[0]
    old_item = FakeItem(
        account=account,
        folder=account.calendar,
        id="old-recurring",
        changekey="old-etag",
        uid="event-uid",
        type="RecurringMaster",
    )
    account.items[old_item.id] = old_item
    account.calendar.items.append(old_item)

    assert destination.update(collection, old_item.id, old_item.changekey, _simple_ics())

    new_item = next(item for item in account.calendar.items if item.id != old_item.id)
    deleted_item = next(
        item for item in FakeItem.instances if item is not old_item and item.id == old_item.id
    )
    assert old_item.save_calls == []
    assert deleted_item.delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE
    assert old_item.id not in account.items
    assert new_item.save_markers == ["1", "2", "0"]
    assert destination._event_types[new_item.id] == "Single"


def test_calendar_in_place_update_does_not_update_uid(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    collection = destination.collections[0]
    ref = destination.put(collection, "event.ics", _simple_ics())
    destination._event_types[ref] = "Single"
    destination._event_has_attachments[ref] = False

    assert destination.update(collection, ref, "etag", _simple_ics(summary="Changed"))

    update_call = account.items[ref].save_calls[-1]
    assert "uid" not in update_call["update_fields"]


def test_calendar_attachment_write_is_pending_and_does_not_send_invitations(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    content = b"agenda bytes"
    encoded = base64.b64encode(content).decode()
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:attachment-event\r\n"
        "DTSTART:20250402T080000Z\r\nDTEND:20250402T090000Z\r\nSUMMARY:Agenda\r\n"
        f"ATTACH;VALUE=BINARY;ENCODING=BASE64;FMTTYPE=text/plain;FILENAME=agenda.txt:{encoded}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()

    ref = destination.put(destination.collections[0], "event.ics", ics)

    item = account.items[ref]
    [attachment] = item.attachments
    assert isinstance(attachment, FileAttachment)
    assert attachment.content == content
    assert item.save_markers == ["1", "0"]
    assert all(call["send_meeting_invitations"] is SEND_TO_NONE for call in item.save_calls)
    assert destination._event_has_attachments[ref] is True


def test_calendar_update_recreates_when_source_removes_existing_attachments(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    monkeypatch.setattr(ews_dest, "EwsDavSource", FakeReader)
    FakeItem.instances.clear()
    account = FakeAccount()
    existing = FakeItem(
        account=account,
        folder=account.calendar,
        id="existing",
        changekey="old-etag",
        uid="event-uid",
        type="Single",
        has_attachments=True,
    )
    existing.attachments = [FileAttachment(name="agenda.txt", content=b"old agenda")]
    account.items[existing.id] = existing
    account.calendar.items.append(existing)
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    collection = destination.collections[0]

    destination.items(collection)

    assert "has_attachments" in account.calendar.query.fields
    assert destination._event_has_attachments[existing.id] is True
    assert destination.update(collection, existing.id, existing.changekey, _simple_ics())

    assert existing.save_calls == []
    assert existing.id not in account.items
    new_item = next(item for item in account.calendar.items if item.id != existing.id)
    assert destination._event_has_attachments[new_item.id] is False
    assert new_item.attachments == []


def test_opted_out_calendar_attachment_copy_preserves_existing_files(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    monkeypatch.setattr(ews_dest, "EwsDavSource", FakeReader)
    _patch_folders(monkeypatch)
    account = FakeAccount()
    existing = FakeItem(
        account=account,
        folder=account.calendar,
        id="existing",
        changekey="old-etag",
        uid="event-uid",
        type="Single",
        has_attachments=True,
    )
    existing.attachments = [FileAttachment(name="agenda.txt", content=b"keep this")]
    account.items[existing.id] = existing
    account.calendar.items.append(existing)
    destination = _make_dest(
        Endpoint("ews"),
        "calendars",
        Options(graph_event_attachments=False),
    )
    destination.account = account
    destination.refresh_folders()
    collection = destination.collections[0]

    destination.items(collection)

    assert destination.preserve_attachments is True
    assert destination.update(collection, existing.id, existing.changekey, _simple_ics())

    updated = account.items[existing.id]
    assert existing.delete_calls == []
    assert updated.save_calls[-1]["update_fields"]
    assert [attachment.content for attachment in updated.attachments] == [b"keep this"]


def test_recurring_create_refreshes_change_key_before_final_marker(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    destination._apply_occurrences = lambda *_args: None
    destination._fetch = lambda _ref, _fields: SimpleNamespace(changekey="fresh-change-key")
    recurring = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event-uid\r\n"
        b"DTSTART:20250402T080000Z\r\nDTEND:20250402T090000Z\r\n"
        b"RRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    ref = destination.put(destination.collections[0], "recurring.ics", recurring)

    item = account.items[ref]
    assert item.save_markers == ["1", "0"]
    assert item.save_change_keys == [f"ck-{ref}", "fresh-change-key"]


def test_calendar_simple_update_conflict_returns_false(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    collection = destination.collections[0]
    destination._event_types["existing"] = "Single"
    destination._event_has_attachments["existing"] = False
    FakeItem.next_save_error = ErrorIrresolvableConflict("conflict")

    assert not destination.update(collection, "existing", "etag", _simple_ics())


def test_calendar_complex_update_recreates_with_pending_marker(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    destination._apply_occurrences = lambda *_args: None
    collection = destination.collections[0]
    recurring = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event-uid\r\n"
        b"DTSTART:20250402T080000Z\r\nDTEND:20250402T090000Z\r\n"
        b"RRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    assert destination.update(collection, "old-event", "old-etag", recurring)
    new_item = next(item for item in collection["folder"].items if item.id != "old-event")
    assert new_item.save_calls[0]["send_meeting_invitations"] is SEND_TO_NONE
    assert new_item.save_calls[-1]["send_meeting_invitations"] is SEND_TO_NONE
    assert new_item.save_markers == ["1", "2", "0"]
    assert new_item.ews_emailsync_pending == "0"
    assert new_item.delete_calls == []
    old_item = next(item for item in FakeItem.instances if item.id == "old-event")
    assert old_item.delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE


def test_calendar_recreate_conflict_removes_new_copy_without_cancellations(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    destination._apply_occurrences = lambda *_args: None
    collection = destination.collections[0]
    recurring = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event-uid\r\n"
        b"DTSTART:20250402T080000Z\r\nDTEND:20250402T090000Z\r\n"
        b"RRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    FakeItem.next_delete_error = ErrorIrresolvableConflict("conflict")

    assert not destination.update(collection, "old-event", "old-etag", recurring)
    assert not any(item.id != "old-event" for item in collection["folder"].items)
    new_item = next(item for item in FakeItem.instances if item.id and item.id != "old-event")
    assert new_item.delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE


def test_calendar_pending_cleanup_deletes_without_cancellations(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    destination._pending["event-uid"] = [("calendar", "stale-event")]

    destination._clear_pending_for_uid("event-uid", "calendar")

    assert FakeItem.instances[-1].delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE
    assert "event-uid" not in destination._pending


def test_calendar_multistep_create_failure_deletes_created_item(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    FakeItem.instances.clear()
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    destination._apply_occurrences = lambda *_args: (_ for _ in ()).throw(RuntimeError("failed"))
    recurring = (
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:event-uid\r\n"
        b"DTSTART:20250402T080000Z\r\nDTEND:20250402T090000Z\r\n"
        b"RRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    with pytest.raises(RuntimeError, match="failed"):
        destination.put(destination.collections[0], "event.ics", recurring)

    assert not account.calendar.items
    assert FakeItem.instances[0].delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE


def test_calendar_items_hide_pending_one_and_prefer_visible_old_item(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    monkeypatch.setattr(ews_dest, "EwsDavSource", FakeReader)
    account = FakeAccount()
    visible = FakeItem(
        account=account,
        folder=account.calendar,
        id="visible",
        uid="same-uid",
        type="Single",
        changekey="ck-visible",
    )
    pending_create = FakeItem(
        account=account,
        folder=account.calendar,
        id="pending-create",
        uid="new-uid",
        type="Single",
        ews_emailsync_pending="1",
    )
    pending_replace = FakeItem(
        account=account,
        folder=account.calendar,
        id="pending-replace",
        uid="same-uid",
        type="Single",
        ews_emailsync_pending="2",
    )
    account.calendar.items.extend((visible, pending_create, pending_replace))
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)

    items = destination.items(destination.collections[0])

    assert [item.ref for item in items] == ["visible"]
    assert destination._pending["new-uid"] == [("calendar", "pending-create")]
    assert destination._pending["same-uid"] == [("calendar", "pending-replace")]


def test_calendar_pending_replace_is_visible_when_old_copy_is_missing(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    monkeypatch.setattr(ews_dest, "EwsDavSource", FakeReader)
    account = FakeAccount()
    replacement = FakeItem(
        account=account,
        folder=account.calendar,
        id="replacement",
        uid="event-uid",
        type="RecurringMaster",
        ews_emailsync_pending="2",
    )
    account.calendar.items.append(replacement)
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)

    items = destination.items(destination.collections[0])

    assert [item.ref for item in items] == ["replacement"]


def test_calendar_occurrence_override_delete_and_missing_warning(monkeypatch, caplog):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    cancelled = FakeItem(
        account=account,
        folder=account.calendar,
        id="cancelled-event",
        changekey="ck-cancelled",
        uid="event-uid",
        type="Occurrence",
        master_id="master",
        original_start=EWSDateTime(2025, 4, 2, 8, tzinfo=EWSTimeZone.from_ms_id("UTC")),
        start=EWSDateTime(2025, 4, 2, 8, tzinfo=EWSTimeZone.from_ms_id("UTC")),
    )
    overridden = FakeItem(
        account=account,
        folder=account.calendar,
        id="overridden-event",
        changekey="ck-overridden",
        uid="event-uid",
        type="Occurrence",
        master_id="master",
        original_start=EWSDateTime(2025, 4, 3, 8, tzinfo=EWSTimeZone.from_ms_id("UTC")),
        start=EWSDateTime(2025, 4, 3, 8, tzinfo=EWSTimeZone.from_ms_id("UTC")),
    )
    account.calendar.occurrences = [cancelled, overridden]
    override = {
        "start": {"dateTime": "2025-04-02T10:00:00", "timeZone": "W. Europe Standard Time"},
        "end": {"dateTime": "2025-04-02T11:00:00", "timeZone": "W. Europe Standard Time"},
        "subject": "Moved",
        "body": {"contentType": "text", "content": "Details"},
    }

    destination._apply_occurrences(
        account.calendar,
        "event-uid",
        "master",
        {"isAllDay": False},
        [(dt.datetime(2025, 4, 3, 8, tzinfo=dt.UTC), override)],
        [dt.datetime(2025, 4, 2, 8, tzinfo=dt.UTC)],
    )

    assert account.calendar.view_calls
    assert cancelled.delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE
    saved = account.items["overridden-event"]
    assert saved.save_calls[0]["send_meeting_invitations"] is SEND_TO_NONE
    assert saved.save_calls[0]["conflict_resolution"] is NEVER_OVERWRITE

    account.calendar.occurrences = []
    destination._apply_occurrences(
        account.calendar,
        "event-uid",
        "master",
        {"isAllDay": False},
        [],
        [dt.datetime(2025, 4, 3, 8, tzinfo=dt.UTC)],
    )
    assert any("did not find an occurrence to delete" in record.message for record in caplog.records)


def test_calendar_occurrence_changes_only_apply_to_new_master(monkeypatch):
    monkeypatch.setattr(ews_dest, "CalendarItem", FakeItem)
    account = FakeAccount()
    destination = _destination(EwsCalendarsDestination, account, monkeypatch)
    cancelled_date = dt.datetime(2025, 4, 2, 8, tzinfo=dt.UTC)
    overridden_date = dt.datetime(2025, 4, 3, 8, tzinfo=dt.UTC)

    def occurrence(item_id, master_id, start):
        return FakeItem(
            account=account,
            folder=account.calendar,
            id=item_id,
            changekey=f"ck-{item_id}",
            uid="event-uid",
            type="Occurrence",
            master_id=master_id,
            original_start=EWSDateTime.from_datetime(start),
            start=EWSDateTime.from_datetime(start),
        )

    old_cancelled = occurrence("old-cancelled", "old-master", cancelled_date)
    new_cancelled = occurrence("new-cancelled", "new-master", cancelled_date)
    old_overridden = occurrence("old-overridden", "old-master", overridden_date)
    new_overridden = occurrence("new-overridden", "new-master", overridden_date)
    account.calendar.occurrences = [
        old_cancelled,
        new_cancelled,
        old_overridden,
        new_overridden,
    ]
    override = {
        "start": {"dateTime": "2025-04-03T10:00:00", "timeZone": "W. Europe Standard Time"},
        "end": {"dateTime": "2025-04-03T11:00:00", "timeZone": "W. Europe Standard Time"},
        "subject": "Moved",
    }

    destination._apply_occurrences(
        account.calendar,
        "event-uid",
        "new-master",
        {"isAllDay": False},
        [(overridden_date, override)],
        [cancelled_date],
    )

    assert old_cancelled.delete_calls == []
    assert new_cancelled.delete_calls[0]["send_meeting_cancellations"] is SEND_TO_NONE
    assert old_overridden.save_calls == []
    assert account.items["new-overridden"].save_calls[0]["send_meeting_invitations"] is SEND_TO_NONE


def test_two_way_validation_and_ews_destination_form_parsing(tmp_path):
    config = JobConfig(
        "EWS destination",
        {
            "mail": {
                "source": Endpoint(
                    "imap",
                    host="imap.example.test",
                    username="alice",
                    password="secret",
                ),
                "dest": Endpoint(
                    "ews",
                    url="https://ews.test/EWS/Exchange.asmx",
                    username="alice@example.test",
                    password="secret",
                ),
            },
            "contacts": {
                "source": Endpoint("carddav", url="https://source.test"),
                "dest": Endpoint(
                    "ews",
                    url="https://ews.test/EWS/Exchange.asmx",
                    username="alice@example.test",
                    password="secret",
                ),
            },
            "calendars": {"source": None, "dest": None},
        },
        Options(two_way=True, sync_interval_minutes=15),
    )
    assert config.two_way_kinds() == []
    assert "Two-way sync requires an IMAP or JMAP mail destination." in config.validate()
    assert _make_dest(config.endpoints["contacts"]["dest"], "contacts").__class__ is EwsContactsDestination

    form = FormData(
        {
            "contacts_dest_type": "ews",
            "contacts_dest_url": "https://ews.test/EWS/Exchange.asmx",
            "contacts_dest_username": "alice@example.test",
            "contacts_dest_password": "secret",
            "contacts_dest_ews_auth": "basic",
        }
    )
    endpoint = _endpoint_from_form(form, "contacts", "dest", tmp_path)

    assert endpoint.type == "ews"
    assert endpoint.ews_auth == "basic"
    assert endpoint.url.endswith("/EWS/Exchange.asmx")
