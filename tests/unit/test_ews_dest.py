import datetime as dt
from types import SimpleNamespace

import pytest
from exchangelib import EWSDateTime, EWSTimeZone
from starlette.datastructures import FormData

from emailsync.accounts import resolve_endpoint
from emailsync.errors import PermanentError
from emailsync.mail import ews_dest
from emailsync.mail.dest import make_dest
from emailsync.mail.ews_dest import EwsDest
from emailsync.mail.ews_source import EwsSource
from emailsync.mail.fingerprint import key_from_ews, summary_from_headers
from emailsync.mail.index import DestIndex
from emailsync.mail.state import DestCopy, StateChange
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import _endpoint_from_form


class FakeQuery:
    def __init__(self, items):
        self.items = list(items)
        self.fields = ()
        self.page_size = None

    def only(self, *fields):
        self.fields = fields
        return self

    def __iter__(self):
        return iter(self.items)


class FakeRoot:
    def __init__(self):
        self.id = "root"
        self.folders = []

    def walk(self):
        return list(self.folders)


class FakeFolder:
    def __init__(
        self,
        folder_id,
        name,
        *,
        parent=None,
        root=None,
        folder_class="IPF.Note",
        items=(),
    ):
        self.id = folder_id
        self.name = name
        self.parent = parent
        self.root = root or (parent if isinstance(parent, FakeRoot) else parent.root if parent else None)
        self.parent_folder_id = SimpleNamespace(id=parent.id) if parent else None
        self.folder_class = folder_class
        self.items = list(items)

    def all(self):
        self.query = FakeQuery(self.items)
        return self.query

    def save(self):
        self.root.folders.append(self)


class FakeAccount:
    def __init__(self, folders=(), items=()):
        self.msg_folder_root = FakeRoot()
        self.items = {item.id: item for item in items}
        self.fetch_calls = []
        for folder in folders:
            folder.root = self.msg_folder_root
            self.msg_folder_root.folders.append(folder)
        for role in ("inbox", "sent", "trash", "junk", "drafts", "archive"):
            setattr(self, role, next((folder for folder in folders if folder.id == role), None))

    def fetch(self, ids, only_fields=None):
        self.fetch_calls.append((ids, only_fields))
        return [self.items[item_id] for item_id, _changekey in ids if item_id in self.items]


class MutableItem:
    def __init__(self, item_id, **fields):
        self.id = item_id
        self.message_id = f"<{item_id}@example.test>"
        self.datetime_sent = dt.datetime(2024, 1, 2, 12, tzinfo=dt.UTC)
        self.author = SimpleNamespace(email_address="sender@example.test")
        self.to_recipients = [SimpleNamespace(email_address="recipient@example.test")]
        self.subject = item_id
        self.is_read = False
        self.is_draft = False
        self.ews_flag_status = None
        self.ews_last_verb_executed = None
        self.mime_content = b"message"
        self.datetime_received = dt.datetime(2024, 1, 2, tzinfo=dt.UTC)
        self.save_calls = []
        self.copy_calls = []
        self.soft_delete_calls = 0
        self.move_calls = []
        self.__dict__.update(fields)

    def save(self, update_fields=None):
        self.save_calls.append(tuple(update_fields or ()))

    def copy(self, folder):
        self.copy_calls.append(folder)

    def soft_delete(self):
        self.soft_delete_calls += 1

    def move(self, folder):
        self.move_calls.append(folder)


def _folder(folder_id, name, *, parent=None, folder_class="IPF.Note", items=()):
    return FakeFolder(
        folder_id,
        name,
        parent=parent,
        folder_class=folder_class,
        items=items,
    )


def _dest(account, options=None):
    destination = EwsDest(Endpoint("ews"), options or Options())
    destination.account = account
    destination.refresh_folders()
    return destination


def _mailbox(email):
    return SimpleNamespace(email_address=email)


def test_resolve_ews_roles_and_create_unknown_and_nested_folders(monkeypatch):
    folders = [
        _folder("inbox", "Inbox"),
        _folder("sent", "Sent Items"),
        _folder("trash", "Deleted Items"),
        _folder("junk", "Junk Email"),
        _folder("drafts", "Drafts"),
    ]
    account = FakeAccount(folders)
    destination = _dest(account)
    created = []

    def make_messages(parent, name):
        folder = _folder(f"created-{len(created)}", name, parent=parent)
        created.append(folder)
        return folder

    monkeypatch.setattr(ews_dest, "Messages", make_messages)

    assert destination.resolve("@inbox") == ("INBOX", True)
    assert destination.resolve("@sent") == ("Sent Items", True)
    assert destination.resolve("@drafts") == ("Drafts", True)
    assert destination.resolve("@trash") == ("Deleted Items", True)
    assert destination.resolve("@junk") == ("Junk Email", True)
    assert destination.resolve("@custom", create=True) == ("Custom", True)
    assert created[0].parent is account.msg_folder_root
    assert destination.resolve("Work/Projects", create=True) == ("Work/Projects", True)
    assert [folder.name for folder in created] == ["Custom", "Work", "Projects"]
    assert created[2].parent is created[1]
    assert destination.folders["Work/Projects"].folder is created[2]


def test_ews_destination_folder_names_match_ews_source_helper():
    inbox = _folder("inbox", "Inbox")
    folders = [
        inbox,
        _folder("nested", "Sub/Folder", parent=inbox, folder_class=None),
        _folder("sent", "Sent Items"),
        _folder("contacts", "Contacts", folder_class="IPF.Contact"),
    ]
    account = FakeAccount(folders)
    destination = _dest(account)
    source = EwsSource(Endpoint("ews"), Options())
    source.account = account

    source_names = {folder.name for folder in source.folders()}

    assert source_names == set(destination.folders)
    assert "INBOX/Sub_Folder" in source_names
    assert "Contacts" not in source_names


def test_resolve_inbox_prefixed_nested_path_creates_under_inbox(monkeypatch):
    inbox = _folder("inbox", "Inbox")
    account = FakeAccount([inbox])
    destination = _dest(account)
    created = []

    def make_messages(parent, name):
        folder = _folder(f"created-{len(created)}", name, parent=parent)
        created.append(folder)
        return folder

    monkeypatch.setattr(ews_dest, "Messages", make_messages)

    assert destination.resolve("Inbox/Projects", create=True) == ("INBOX/Projects", True)
    assert created[0].parent is inbox
    assert destination.folders["INBOX/Projects"].folder is created[0]


def test_distinguished_roles_take_precedence_over_inferred_folder_names():
    inbox = _folder("inbox", "Inbox")
    custom_sent = _folder("custom-sent", "Sent", parent=inbox)
    sent_items = _folder("sent", "Sent Items")
    account = FakeAccount([custom_sent, inbox, sent_items])
    destination = _dest(account)

    source = EwsSource(Endpoint("ews"), Options())
    source.account = account
    source_folders = source.folders()

    assert destination.resolve("@sent") == ("Sent Items", True)
    assert [(folder.name, folder.role) for folder in source_folders] == [
        ("INBOX/Sent", "sent"),
        ("INBOX", "inbox"),
        ("Sent Items", "sent"),
    ]


@pytest.mark.parametrize("include_message_id", [True, False])
def test_key_from_ews_matches_summary_from_headers(include_message_id):
    headers = (
        (b"Message-ID: <key@example.test>\r\n" if include_message_id else b"")
        + b"Date: Tue, 02 Jan 2024 12:00:00 +0000\r\n"
        + b"From: Sender <SENDER@example.test>\r\n"
        + b"To: Receiver <RECIPIENT@example.test>\r\n"
        + b"Subject: Matching subject\r\n\r\n"
    )
    item = SimpleNamespace(
        message_id="<key@example.test>" if include_message_id else None,
        datetime_sent=dt.datetime(2024, 1, 2, 12, tzinfo=dt.UTC),
        author=_mailbox("SENDER@example.test"),
        to_recipients=[_mailbox("RECIPIENT@example.test")],
        subject="Matching subject",
    )

    assert key_from_ews(item) == summary_from_headers(headers)["key"]


def test_index_maps_ews_flags_and_skips_exception_items(caplog):
    item = MutableItem(
        "indexed",
        is_read=True,
        is_draft=True,
        ews_flag_status=2,
        ews_last_verb_executed=103,
    )
    folder = _folder("inbox", "Inbox", items=[item, RuntimeError("bad item")])
    destination = _dest(FakeAccount([folder]), Options(sync_flags_labels=True))
    index = DestIndex()

    destination.index_folder("INBOX", index)

    key = key_from_ews(item)
    assert index.count("INBOX", key) == 1
    copy = index.copies(key)[0]
    assert copy.ref == f"INBOX:{item.id}"
    assert copy.flags == frozenset({"\\seen", "\\flagged", "\\draft", "\\answered"})
    assert "Skipped 1 EWS items in folder INBOX" in caplog.text
    assert destination.folders["INBOX"].folder.query.fields == (
        "id",
        "message_id",
        "datetime_sent",
        "author",
        "to_recipients",
        "subject",
        "is_read",
        "is_draft",
        "ews_flag_status",
        "ews_last_verb_executed",
    )


def test_upload_maps_flags_delivery_time_and_honors_done(monkeypatch):
    inbox = _folder("inbox", "Inbox")
    work = _folder("work", "Work")
    no_date = _folder("no-date", "NoDate")
    destination = _dest(FakeAccount([inbox, work, no_date]))
    created = []

    class FakeMessage(MutableItem):
        def __init__(self, **kwargs):
            super().__init__(f"new-{len(created)}")
            self.kwargs = kwargs
            self.id = None
            created.append(self)

        def save(self, update_fields=None):
            self.id = f"new-{len(created)}"

    monkeypatch.setattr(ews_dest, "Message", FakeMessage)
    internaldate = dt.datetime(2020, 1, 2, 3, 4, 5, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
    done = {}

    first = destination.upload(
        b"raw",
        ["INBOX", "Work"],
        ["\\Seen", "\\Flagged", "\\Draft", "\\Answered"],
        internaldate,
        "key",
        DestIndex(),
        done=done,
    )
    second = destination.upload(
        b"retry",
        ["INBOX", "Work"],
        [],
        None,
        "key",
        DestIndex(),
        done=done,
    )
    without_date = destination.upload(
        b"no date",
        ["NoDate"],
        [],
        None,
        "key",
        DestIndex(),
    )

    assert first == "INBOX:new-1;Work:new-2"
    assert second == first
    assert without_date == "NoDate:new-3"
    assert len(created) == 3
    assert created[0].kwargs["is_read"] is True
    assert created[0].kwargs["ews_message_flags"] == 9
    assert created[0].kwargs["ews_flag_status"] == 2
    assert created[0].kwargs["ews_last_verb_executed"] == 102
    assert created[0].kwargs["ews_delivery_time"].hour == 8
    assert created[0].kwargs["ews_delivery_time"].utcoffset() == dt.timedelta(0)
    assert "ews_delivery_time" not in created[2].kwargs


def test_upload_maps_ews_message_size_exceeded_to_permanent_error(monkeypatch):
    destination = _dest(FakeAccount([_folder("work", "Work")]))

    class ErrorMessageSizeExceeded(Exception):
        pass

    class FakeMessage:
        id = None

        def __init__(self, **_kwargs):
            pass

        def save(self):
            pass

    def reject_size(_function, *_args, **_kwargs):
        raise ErrorMessageSizeExceeded("Exchange message size exceeded")

    monkeypatch.setattr(ews_dest, "Message", FakeMessage)
    monkeypatch.setattr(ews_dest, "call_ews", reject_size)
    raw = b"x" * (2 * 1024 * 1024)

    with pytest.raises(PermanentError) as error:
        destination.upload(raw, ["Work"], [], None, "key", DestIndex())

    assert "2.0 MB" in str(error.value)
    assert "Exchange message size exceeded" in str(error.value)


def test_utc_delivery_time_accepts_ews_datetime():
    value = EWSDateTime(2024, 1, 2, 3, 4, 5, tzinfo=EWSTimeZone("UTC"))

    converted = ews_dest._utc_ews_datetime(value)

    assert isinstance(converted, EWSDateTime)
    assert converted.tzinfo.ms_id == "UTC"
    assert converted == value.astimezone(EWSTimeZone("UTC"))


def test_upload_reconnects_when_a_new_folder_is_not_visible_on_existing_account(monkeypatch):
    stale_account = FakeAccount([_folder("inbox", "Inbox")])
    new_folder = _folder("external", "External")
    refreshed_account = FakeAccount([_folder("inbox", "Inbox"), new_folder])
    destination = _dest(stale_account)
    reconnects = []

    def reconnect():
        reconnects.append(True)
        destination.account = refreshed_account
        destination.refresh_folders()

    class FakeMessage:
        id = "created-item"
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.instances.append(self)

        def save(self):
            pass

    monkeypatch.setattr(ews_dest, "Message", FakeMessage)
    monkeypatch.setattr(destination, "reconnect", reconnect)

    ref = destination.upload(b"raw", ["External"], [], None, "key", DestIndex())

    assert reconnects == [True]
    assert ref == "External:created-item"
    assert FakeMessage.instances[0].kwargs["account"] is refreshed_account
    assert FakeMessage.instances[0].kwargs["folder"] is new_folder


def test_apply_state_updates_flags_copies_removes_and_reports_unsupported(monkeypatch):
    inbox = _folder("inbox", "Inbox")
    old_folder = _folder("old", "Old")
    account = FakeAccount([inbox, old_folder])
    first = MutableItem("first", ews_last_verb_executed=102)
    second = MutableItem("second")
    account.items = {"first": first, "second": second}
    destination = _dest(account)
    created = []

    def make_messages(parent, name):
        folder = _folder(f"created-{len(created)}", name, parent=parent)
        created.append(folder)
        return folder

    monkeypatch.setattr(ews_dest, "Messages", make_messages)
    source_copy = DestCopy("INBOX:first", frozenset({"INBOX"}), frozenset({"\\answered"}))
    removed_copy = DestCopy("Old:second", frozenset({"Old"}), frozenset())
    change = StateChange(
        "source-key",
        [source_copy, removed_copy],
        [
            (
                source_copy,
                frozenset({"\\seen", "\\flagged"}),
                frozenset({"\\answered", "\\draft", "project"}),
            )
        ],
        ["New/Nested"],
        ["Old"],
    )

    result = destination.apply_state([change], retry=lambda operation: operation())

    assert result == {}
    assert result.unsupported_flags == {"source-key": frozenset({"\\draft", "project"})}
    assert first.is_read is True
    assert first.ews_flag_status == 2
    assert first.ews_last_verb_executed is None
    assert first.save_calls == [("is_read", "ews_flag_status", "ews_last_verb_executed")]
    assert first.copy_calls == [destination.folders["New/Nested"].folder]
    assert second.soft_delete_calls == 1


def test_to_trash_skips_existing_trash_copy():
    inbox = _folder("inbox", "Inbox")
    trash = _folder("trash", "Deleted Items")
    first = MutableItem("first")
    second = MutableItem("second")
    account = FakeAccount([inbox, trash], [first, second])
    destination = _dest(account)
    copies = [
        DestCopy("Deleted Items:first", frozenset({"Deleted Items"}), frozenset()),
        DestCopy("INBOX:second", frozenset({"INBOX"}), frozenset()),
    ]

    assert destination.to_trash(copies) == 1
    assert first.move_calls == []
    assert second.move_calls == [trash]


def test_ews_destination_is_one_way_and_form_parses_destination_auth(tmp_path):
    config = JobConfig(
        "EWS destination",
        {
            "mail": {
                "source": Endpoint("imap", host="imap.example.test", username="alice"),
                "dest": Endpoint("ews", url="https://mail.example.test/EWS/Exchange.asmx"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(two_way=True, sync_interval_minutes=15),
    )
    errors = config.validate()
    assert config.two_way_kinds() == []
    assert "Two-way sync requires an IMAP or JMAP mail destination." in errors
    assert not any("unsupported type" in error for error in errors)

    endpoint = _endpoint_from_form(
        FormData(
            {
                "mail_dest_type": "ews",
                "mail_dest_url": "https://mail.example.test/EWS/Exchange.asmx",
                "mail_dest_username": "alice@example.test",
                "mail_dest_password": "password",
                "mail_dest_ews_auth": "basic",
            }
        ),
        "mail",
        "dest",
        tmp_path,
    )
    assert endpoint.type == "ews"
    assert endpoint.ews_auth == "basic"
    assert endpoint.url.endswith("/EWS/Exchange.asmx")
    assert isinstance(make_dest(endpoint, Options()), EwsDest)


@pytest.mark.parametrize(
    ("admin_mode", "access_type"),
    [
        ("ews_impersonation", "impersonation"),
        ("ews_delegate", "delegate"),
    ],
)
def test_saved_ews_admin_accounts_resolve_for_destination_act_as(tmp_path, admin_mode, access_type):
    endpoint = _endpoint_from_form(
        FormData(
            {
                "mail_dest_type": "ews",
                "mail_dest_account_id": "1",
                "mail_dest_act_as": "target@example.test",
            }
        ),
        "mail",
        "dest",
        tmp_path,
    )
    resolved = resolve_endpoint(
        endpoint,
        {
            1: {
                "name": "EWS admin",
                "config": {
                    "type": "ews",
                    "url": "https://mail.example.test/EWS/Exchange.asmx",
                    "username": "admin@example.test",
                    "auth_method": "password",
                    "admin_mode": admin_mode,
                    "ews_auth": "basic",
                },
                "secrets": {"password": "admin-password"},
            }
        },
    )

    assert resolved.act_as == "target@example.test"
    assert resolved.ews_access_type == access_type
    assert resolved.ews_auth == "basic"
    assert resolved.login_username == "admin@example.test"
