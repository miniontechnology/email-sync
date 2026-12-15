from copy import deepcopy
from types import SimpleNamespace

import pytest
from exchangelib import EWSDateTime, EWSTimeZone
from exchangelib.errors import ErrorAccessDenied, ErrorOutlookRuleBlobExists
from exchangelib.properties import (
    Actions as EwsActions,
)
from exchangelib.properties import (
    Address,
    Conditions,
    CopyToFolder,
    Exceptions,
    FolderId,
    ItemId,
    MoveToFolder,
    WithinDateRange,
    WithinSizeRange,
)
from exchangelib.properties import (
    Rule as EwsRule,
)
from exchangelib.services import CreateInboxRule, DeleteInboxRule, SetInboxRule
from exchangelib.settings import OofSettings
from exchangelib.util import MNS
from exchangelib.version import Build, Version

from emailsync.errors import AuthError, PermanentError
from emailsync.options import Endpoint
from emailsync.settings import ews
from emailsync.settings.ews import (
    EWS_ONLY_CONDITION_KEYS,
    EwsCreateInboxRule,
    EwsDeleteInboxRule,
    EwsSetInboxRule,
    EwsSettingsClient,
    _action_from_graph,
    _action_to_graph,
    _condition_from_graph,
    _condition_to_graph,
)

_ADDRESS = "person@example.test"
_ADDRESS_VALUE = [{"emailAddress": {"address": _ADDRESS, "name": "Person"}}]
_DATE_START = EWSDateTime(2024, 2, 3, 4, 5, tzinfo=EWSTimeZone("UTC"))
_DATE_END = EWSDateTime(2024, 2, 4, 4, 5, tzinfo=EWSTimeZone("UTC"))


class FakeAccount:
    def __init__(self, rules=(), oof_settings=None, msg_folder_root=None):
        self._rules = list(rules)
        self._oof_settings = oof_settings or OofSettings(
            state=OofSettings.DISABLED,
            external_audience="All",
            internal_reply="",
            external_reply="",
        )
        self.msg_folder_root = msg_folder_root
        self.inbox = None
        self.trash = None
        self.junk = None
        self.archive = None
        self.create_calls = []
        self.set_calls = []
        self.delete_calls = []
        self.rule_blob_options = []

    @property
    def rules(self):
        return list(self._rules)

    def create_rule(self, rule):
        self.create_calls.append(rule)
        rule.id = f"rule-{len(self._rules) + 1}"
        rule.priority += 1
        self._rules.append(deepcopy(rule))

    def set_rule(self, rule):
        self.set_calls.append(deepcopy(rule))
        self._rules = [deepcopy(rule) if str(item.id) == str(rule.id) else item for item in self._rules]

    def delete_rule(self, rule):
        self.delete_calls.append(rule)
        self._rules = [item for item in self._rules if str(item.id) != str(rule.id)]

    @property
    def oof_settings(self):
        return self._oof_settings

    @oof_settings.setter
    def oof_settings(self, value):
        self._oof_settings = value


def _client(monkeypatch, account, log=None):
    endpoint = Endpoint(
        "ews_settings",
        url="https://ews.example.test/EWS/Exchange.asmx",
        username="admin@example.test",
        password="password",
        ews_auth="basic",
    )
    monkeypatch.setattr(ews, "make_ews_account", lambda _endpoint: account)
    return EwsSettingsClient(endpoint, log=log)


def _patch_rule_services(monkeypatch):
    def service_for(method):
        class FakeRuleService:
            def __init__(self, account):
                self.account = account

            def get(self, *, rule, remove_outlook_rule_blob):
                self.account.rule_blob_options.append(remove_outlook_rule_blob)
                return getattr(self.account, method)(rule)

        return FakeRuleService

    monkeypatch.setattr(ews, "EwsCreateInboxRule", service_for("create_rule"))
    monkeypatch.setattr(ews, "EwsSetInboxRule", service_for("set_rule"))
    monkeypatch.setattr(ews, "EwsDeleteInboxRule", service_for("delete_rule"))


def _rule(rule_id="rule-1", **kwargs):
    values = {
        "id": rule_id,
        "display_name": "Example",
        "priority": 1,
        "is_enabled": True,
        "is_not_supported": False,
        "is_in_error": False,
        "conditions": Conditions(),
        "exceptions": Exceptions(),
        "actions": EwsActions(),
    }
    values.update(kwargs)
    return EwsRule(**values)


@pytest.mark.parametrize(
    ("ews_name", "graph_name", "ews_value", "graph_value"),
    [
        ("contains_body_strings", "bodyContains", ["body"], ["body"]),
        ("contains_header_strings", "headerContains", ["header"], ["header"]),
        ("contains_recipient_strings", "recipientContains", ["recipient"], ["recipient"]),
        ("contains_sender_strings", "senderContains", ["sender"], ["sender"]),
        ("contains_subject_or_body_strings", "bodyOrSubjectContains", ["either"], ["either"]),
        ("contains_subject_strings", "subjectContains", ["subject"], ["subject"]),
        ("categories", "categories", ["Finance"], ["Finance"]),
        ("from_addresses", "fromAddresses", [Address(email_address=_ADDRESS, name="Person")], _ADDRESS_VALUE),
        (
            "sent_to_addresses",
            "sentToAddresses",
            [Address(email_address=_ADDRESS, name="Person")],
            _ADDRESS_VALUE,
        ),
        ("has_attachments", "hasAttachments", True, True),
        ("importance", "importance", "High", "high"),
        ("sensitivity", "sensitivity", "Private", "private"),
        ("flagged_for_action", "messageActionFlag", "FollowUp", "FollowUp"),
        ("is_automatic_forward", "isAutomaticForward", True, True),
        ("is_automatic_reply", "isAutomaticReply", True, True),
        ("is_encrypted", "isEncrypted", True, True),
        ("is_meeting_request", "isMeetingRequest", True, True),
        ("is_meeting_response", "isMeetingResponse", True, True),
        ("is_ndr", "isNonDeliveryReport", True, True),
        ("not_sent_to_me", "notSentToMe", True, True),
        ("sent_cc_me", "sentCcMe", True, True),
        ("sent_only_to_me", "sentOnlyToMe", True, True),
        ("sent_to_me", "sentToMe", True, True),
        ("sent_to_or_cc_me", "sentToOrCcMe", True, True),
        ("is_approval_request", "isApprovalRequest", True, True),
        ("is_permission_controlled", "isPermissionControlled", True, True),
        ("is_read_receipt", "isReadReceipt", True, True),
        ("is_signed", "isSigned", True, True),
        ("is_voicemail", "isVoicemail", True, True),
        ("item_classes", "itemClasses", ["IPM.Note"], ["IPM.Note"]),
        ("message_classifications", "messageClassifications", ["class-1"], ["class-1"]),
        ("from_connected_accounts", "fromConnectedAccounts", ["account-1"], ["account-1"]),
    ],
)
def test_condition_fields_map_to_and_from_canonical_names(ews_name, graph_name, ews_value, graph_value):
    canonical = _condition_to_graph(Conditions(**{ews_name: ews_value}))
    assert canonical == {graph_name: graph_value}

    restored = _condition_from_graph(canonical)
    actual = getattr(restored, ews_name)
    if ews_name in ("from_addresses", "sent_to_addresses"):
        assert [(item.email_address, item.name) for item in actual] == [(_ADDRESS, "Person")]
    elif ews_name == "importance":
        assert actual == "High"
    elif ews_name == "sensitivity":
        assert actual == "Private"
    else:
        assert actual == ews_value


def test_size_range_values_are_preserved_between_ews_and_graph_kilobytes():
    condition = Conditions(
        within_size_range=WithinSizeRange(minimum_size=10, maximum_size=20),
    )
    canonical = _condition_to_graph(condition)
    assert canonical == {"withinSizeRange": {"minimumSize": 10, "maximumSize": 20}}

    restored = _condition_from_graph(canonical)
    assert restored.within_size_range.minimum_size == 10
    assert restored.within_size_range.maximum_size == 20


def test_size_range_maps_ews_maximum_integer_to_graph_unbounded_sentinel():
    condition = Conditions(
        within_size_range=WithinSizeRange(minimum_size=0, maximum_size=2_147_483_647),
    )
    canonical = _condition_to_graph(condition)

    assert canonical == {"withinSizeRange": {"minimumSize": 0, "maximumSize": 2_147_483_647}}
    restored = _condition_from_graph(canonical)
    assert restored.within_size_range.maximum_size == 2_147_483_647


@pytest.mark.parametrize(
    ("service_class", "parent_class"),
    [
        (EwsCreateInboxRule, CreateInboxRule),
        (EwsSetInboxRule, SetInboxRule),
        (EwsDeleteInboxRule, DeleteInboxRule),
    ],
)
def test_inbox_rule_write_payload_targets_mailbox_and_preserves_client_rules(service_class, parent_class):
    version = Version(build=Build(15, 0, 0, 0), api_version="Exchange2016")
    account = SimpleNamespace(
        primary_smtp_address="target@example.test",
        version=version,
        protocol=SimpleNamespace(version=version),
    )
    rule = _rule()
    service = service_class(account=account)

    payload = service.get_payload(rule=rule, remove_outlook_rule_blob=False)
    children = list(payload)

    assert isinstance(service, parent_class)
    assert [child.tag for child in children] == [
        f"{{{MNS}}}MailboxSmtpAddress",
        f"{{{MNS}}}RemoveOutlookRuleBlob",
        f"{{{MNS}}}Operations",
    ]
    assert children[0].text == "target@example.test"
    assert children[1].text == "0"


def test_ews_only_conditions_round_trip_and_keep_camel_case_keys():
    condition = Conditions(
        item_classes=["IPM.Note"],
        message_classifications=["class-1"],
        from_connected_accounts=["account-1"],
        within_date_range=WithinDateRange(start_date_time=_DATE_START, end_date_time=_DATE_END),
    )

    canonical = _condition_to_graph(condition)
    assert set(canonical) == EWS_ONLY_CONDITION_KEYS
    assert canonical["withinDateRange"] == {
        "startDateTime": "2024-02-03T04:05:00Z",
        "endDateTime": "2024-02-04T04:05:00Z",
    }

    restored = _condition_from_graph(canonical)
    assert _condition_to_graph(restored) == canonical


def test_all_action_fields_round_trip_and_folder_changekeys_are_ignored():
    address = Address(email_address=_ADDRESS, name="Person")
    actions = EwsActions(
        assign_categories=["Finance"],
        copy_to_folder=CopyToFolder(folder_id=FolderId(id="copy-id", changekey="copy-change")),
        delete=True,
        forward_as_attachment_to_recipients=[address],
        forward_to_recipients=[address],
        mark_importance="High",
        mark_as_read=True,
        move_to_folder=MoveToFolder(folder_id=FolderId(id="move-id", changekey="move-change")),
        permanent_delete=True,
        redirect_to_recipients=[address],
        send_sms_alert_to_recipients=[address],
        server_reply_with_message=ItemId(id="template-id"),
        stop_processing_rules=True,
    )

    canonical = _action_to_graph(actions)
    assert canonical == {
        "assignCategories": ["Finance"],
        "copyToFolder": "copy-id",
        "delete": True,
        "forwardAsAttachmentTo": _ADDRESS_VALUE,
        "forwardTo": _ADDRESS_VALUE,
        "markImportance": "high",
        "markAsRead": True,
        "moveToFolder": "move-id",
        "permanentDelete": True,
        "redirectTo": _ADDRESS_VALUE,
        "sendSmsAlertTo": _ADDRESS_VALUE,
        "serverReplyWithMessage": "template-id",
        "stopProcessingRules": True,
    }
    restored = _action_from_graph(canonical)
    assert _action_to_graph(restored) == canonical
    assert restored.copy_to_folder.folder_id.changekey is None
    assert restored.move_to_folder.folder_id.changekey is None


def test_rule_crud_returns_the_server_stored_form_and_sequence_only_update_works(monkeypatch):
    account = FakeAccount()
    _patch_rule_services(monkeypatch)
    client = _client(monkeypatch, account)
    created = client.create_rule(
        {
            "displayName": "New rule",
            "sequence": 2,
            "isEnabled": True,
            "conditions": {"subjectContains": ["receipt"]},
            "exceptions": {},
            "actions": {"moveToFolder": "folder-id"},
        }
    )

    assert created["id"] == "rule-1"
    assert created["displayName"] == "New rule"
    assert created["sequence"] == 3
    assert created["actions"]["moveToFolder"] == "folder-id"

    updated = client.update_rule("rule-1", {"sequence": 7})
    assert updated["sequence"] == 7
    assert updated["displayName"] == "New rule"
    assert updated["conditions"] == {"subjectContains": ["receipt"]}
    assert account.set_calls[-1].priority == 7

    assert client.delete_rule("rule-1") is True
    assert account.delete_calls[0].id == "rule-1"
    assert account.rule_blob_options == [False, False, False]
    assert client.rules() == []


def test_create_rule_does_not_match_an_existing_same_named_rule(monkeypatch):
    existing = _rule(
        display_name="New rule",
        conditions=Conditions(contains_subject_strings=["old"]),
        actions=EwsActions(mark_as_read=True),
    )
    account = FakeAccount(rules=[existing])
    _patch_rule_services(monkeypatch)
    client = _client(monkeypatch, account)

    created = client.create_rule(
        {
            "displayName": "New rule",
            "conditions": {"subjectContains": ["new"]},
            "actions": {"moveToFolder": "folder-id"},
        }
    )

    assert created["id"] == "rule-2"
    assert created["conditions"] == {"subjectContains": ["new"]}
    assert created["actions"] == {"moveToFolder": "folder-id"}


def test_create_rule_accepts_server_added_address_names(monkeypatch):
    class AddressNameAccount(FakeAccount):
        def create_rule(self, rule):
            super().create_rule(rule)
            self._rules[-1].conditions.from_addresses[0].name = "Exchange name"

    account = AddressNameAccount()
    _patch_rule_services(monkeypatch)
    client = _client(monkeypatch, account)

    created = client.create_rule(
        {
            "displayName": "Named sender",
            "conditions": {"fromAddresses": [{"emailAddress": {"address": _ADDRESS}}]},
            "actions": {"markAsRead": True},
        }
    )

    assert created["id"] == "rule-1"
    assert created["conditions"]["fromAddresses"] == [
        {"emailAddress": {"address": _ADDRESS, "name": "Exchange name"}}
    ]


def test_create_rule_disambiguates_new_same_named_rules_by_content(monkeypatch):
    class DuplicateRuleAccount(FakeAccount):
        def create_rule(self, rule):
            super().create_rule(rule)
            duplicate = deepcopy(self._rules[-1])
            duplicate.id = "duplicate"
            duplicate.conditions = Conditions(contains_subject_strings=["different"])
            duplicate.actions = EwsActions(mark_as_read=True)
            self._rules.append(duplicate)

    account = DuplicateRuleAccount()
    _patch_rule_services(monkeypatch)
    client = _client(monkeypatch, account)

    created = client.create_rule(
        {
            "displayName": "Same name",
            "conditions": {"subjectContains": ["requested"]},
            "actions": {"moveToFolder": "folder-id"},
        }
    )

    assert created["id"] == "rule-1"
    assert created["conditions"] == {"subjectContains": ["requested"]}
    assert created["actions"] == {"moveToFolder": "folder-id"}


def test_outlook_client_side_rule_error_is_mapped_to_permanent_error(monkeypatch):
    account = FakeAccount()
    client = _client(monkeypatch, account)
    _patch_rule_services(monkeypatch)

    class ClientSideRuleService:
        def __init__(self, account):
            pass

        def get(self, **kwargs):
            raise ErrorOutlookRuleBlobExists("client-side rule blob")

    monkeypatch.setattr(ews, "EwsCreateInboxRule", ClientSideRuleService)

    with pytest.raises(PermanentError) as exc_info:
        client.create_rule({"displayName": "Rule"})

    assert str(exc_info.value) == (
        "This mailbox has Outlook client-side rules that Exchange would delete if server rules were changed; "
        "remove or convert them in Outlook first."
    )


def test_rules_map_all_metadata_and_reread_the_server_list(monkeypatch):
    source = _rule(
        display_name="Stored",
        priority=3,
        is_enabled=False,
        is_not_supported=True,
        is_in_error=True,
        conditions=Conditions(contains_subject_strings=["meeting"]),
        exceptions=Exceptions(categories=["Personal"]),
        actions=EwsActions(mark_as_read=True),
    )
    client = _client(monkeypatch, FakeAccount(rules=[source]))

    assert client.rules() == [
        {
            "id": "rule-1",
            "displayName": "Stored",
            "sequence": 3,
            "isEnabled": False,
            "isReadOnly": True,
            "hasError": True,
            "conditions": {"subjectContains": ["meeting"]},
            "exceptions": {"categories": ["Personal"]},
            "actions": {"markAsRead": True},
        }
    ]


def test_ews_access_denied_is_mapped_to_auth_error(monkeypatch):
    class DeniedAccount(FakeAccount):
        @property
        def rules(self):
            raise ErrorAccessDenied("denied")

    client = _client(monkeypatch, DeniedAccount())

    with pytest.raises(AuthError, match="EWS access was denied"):
        client.rules()


def test_automatic_replies_omit_server_dates_when_not_scheduled(monkeypatch):
    account = FakeAccount(
        oof_settings=OofSettings(
            state=OofSettings.DISABLED,
            external_audience="Known",
            start=_DATE_START,
            end=_DATE_END,
            internal_reply="internal",
            external_reply="external",
        )
    )
    client = _client(monkeypatch, account)

    assert client.automatic_replies() == {
        "status": "disabled",
        "externalAudience": "contactsOnly",
        "internalReplyMessage": "internal",
        "externalReplyMessage": "external",
    }


def test_set_automatic_replies_writes_and_rereads_oof(monkeypatch):
    account = FakeAccount()
    client = _client(monkeypatch, account)
    setting = {
        "status": "scheduled",
        "externalAudience": "contactsOnly",
        "internalReplyMessage": "internal",
        "externalReplyMessage": "external",
        "scheduledStartDateTime": {"dateTime": "2025-05-01T09:00:00", "timeZone": "UTC"},
        "scheduledEndDateTime": {"dateTime": "2025-05-08T17:00:00", "timeZone": "UTC"},
    }

    saved = client.set_automatic_replies(setting)

    assert account.oof_settings.state == OofSettings.SCHEDULED
    assert account.oof_settings.external_audience == "Known"
    assert isinstance(account.oof_settings.start, EWSDateTime)
    assert saved == setting


@pytest.mark.parametrize("status", ["alwaysEnabled", "scheduled"])
@pytest.mark.parametrize(
    ("internal_reply", "external_reply", "expected"),
    [("", "external", ("external", "external")), ("internal", "", ("internal", "internal"))],
)
def test_enabled_automatic_replies_fill_missing_message(
    monkeypatch, status, internal_reply, external_reply, expected
):
    account = FakeAccount()
    client = _client(monkeypatch, account)
    setting = {
        "status": status,
        "internalReplyMessage": internal_reply,
        "externalReplyMessage": external_reply,
    }
    if status == "scheduled":
        setting.update(
            scheduledStartDateTime={"dateTime": "2025-05-01T09:00:00", "timeZone": "UTC"},
            scheduledEndDateTime={"dateTime": "2025-05-08T17:00:00", "timeZone": "UTC"},
        )

    client.set_automatic_replies(setting)

    assert (account.oof_settings.internal_reply, account.oof_settings.external_reply) == expected


@pytest.mark.parametrize("status", ["alwaysEnabled", "scheduled"])
def test_empty_external_automatic_reply_is_internal_only(monkeypatch, status):
    account = FakeAccount()
    logs = []
    client = _client(monkeypatch, account, log=lambda level, message: logs.append((level, message)))
    setting = {
        "status": status,
        "externalAudience": "all",
        "internalReplyMessage": "Internal-only reply",
        "externalReplyMessage": "",
    }
    if status == "scheduled":
        setting.update(
            scheduledStartDateTime={"dateTime": "2025-05-01T09:00:00", "timeZone": "UTC"},
            scheduledEndDateTime={"dateTime": "2025-05-08T17:00:00", "timeZone": "UTC"},
        )

    saved = client.set_automatic_replies(setting)

    assert account.oof_settings.external_audience == "None"
    assert account.oof_settings.internal_reply == "Internal-only reply"
    assert account.oof_settings.external_reply == "Internal-only reply"
    assert saved["externalAudience"] == "none"
    assert saved["externalReplyMessage"] == "Internal-only reply"
    assert logs == [
        (
            "info",
            "External Exchange automatic-reply message is empty; limiting replies to internal senders.",
        )
    ]


@pytest.mark.parametrize("status", ["alwaysEnabled", "scheduled"])
def test_enabled_automatic_replies_use_and_log_default_when_both_messages_are_empty(monkeypatch, status):
    account = FakeAccount()
    logs = []
    client = _client(monkeypatch, account, log=lambda level, message: logs.append((level, message)))
    setting = {"status": status, "internalReplyMessage": "", "externalReplyMessage": ""}
    if status == "scheduled":
        setting.update(
            scheduledStartDateTime={"dateTime": "2025-05-01T09:00:00", "timeZone": "UTC"},
            scheduledEndDateTime={"dateTime": "2025-05-08T17:00:00", "timeZone": "UTC"},
        )

    client.set_automatic_replies(setting)

    default = "I am away and will reply when I return."
    assert (account.oof_settings.internal_reply, account.oof_settings.external_reply) == (
        default,
        default,
    )
    assert logs == [("info", "Both Exchange automatic-reply messages are empty; using default text.")]


class FakeFolder:
    def __init__(self, folder_id, name, parent=None):
        self.id = folder_id
        self.name = name
        self.parent_folder_id = SimpleNamespace(id=parent.id) if parent else None
        self.folder_class = "IPF.Note"
        self.children = []
        if parent is not None:
            parent.children.append(self)

    def walk(self):
        for child in self.children:
            yield child
            yield from child.walk()


class FakeMessages:
    next_id = 0

    def __init__(self, parent, name):
        self.parent = parent
        self.name = name
        self.id = None

    def save(self):
        type(self).next_id += 1
        folder = FakeFolder(f"created-{type(self).next_id}", self.name, self.parent)
        self.id = folder.id
        return folder


def _folder_account(*, distinguished_archive=True, extra_top_level_archive=False):
    root = FakeFolder("root", "Root")
    inbox = FakeFolder("inbox-id", "Inbox", root)
    trash = FakeFolder("trash-id", "Deleted Items", root)
    junk = FakeFolder("junk-id", "Junk Email", root)
    archive = FakeFolder("archive-id", "Archive", root)
    if extra_top_level_archive:
        FakeFolder("custom-archive-id", "Archive", root)
    projects = FakeFolder("projects-id", "Projects", root)
    FakeFolder("project-archive-id", "Archive", projects)
    FakeFolder("project-sub-id", "Sub", projects)
    FakeFolder("receipts-id", "Receipts", inbox)
    account = FakeAccount(msg_folder_root=root)
    account.inbox = inbox
    account.trash = trash
    account.junk = junk
    if distinguished_archive:
        account.archive = archive
    return account


def test_folders_reuse_ews_walker_and_ensure_nested_folders(monkeypatch):
    FakeMessages.next_id = 0
    monkeypatch.setattr(ews, "Messages", FakeMessages)
    account = _folder_account()
    client = _client(monkeypatch, account)

    ids_to_paths, paths_to_ids = client.folders()
    assert ids_to_paths["projects-id"] == "Projects"
    assert ids_to_paths["project-sub-id"] == "Projects/Sub"
    assert ids_to_paths["receipts-id"] == "INBOX/Receipts"
    assert ids_to_paths["inbox-id"] == "@inbox"
    assert ids_to_paths["trash-id"] == "@trash"
    assert ids_to_paths["junk-id"] == "@junk"
    assert ids_to_paths["archive-id"] == "@archive"
    assert ids_to_paths["project-archive-id"] == "Projects/Archive"
    assert ids_to_paths["inbox"] == "@inbox"
    assert paths_to_ids["projects/sub"] == "project-sub-id"
    assert paths_to_ids["@archive"] == "archive-id"
    assert paths_to_ids["projects/archive"] == "project-archive-id"

    new_project_folder_id = client.ensure_folder("Projects/Sub/New")
    new_inbox_folder_id = client.ensure_folder("INBOX/Receipts/2025")
    assert client.ensure_folder("@archive") == "archive-id"
    assert client.folders()[0][new_project_folder_id] == "Projects/Sub/New"
    assert client.folders()[0][new_inbox_folder_id] == "INBOX/Receipts/2025"


def test_folders_omit_archive_when_the_server_has_no_archive(monkeypatch):
    root = FakeFolder("root", "Root")
    inbox = FakeFolder("inbox-id", "Inbox", root)
    trash = FakeFolder("trash-id", "Deleted Items", root)
    junk = FakeFolder("junk-id", "Junk Email", root)
    account = FakeAccount(msg_folder_root=root)
    account.inbox = inbox
    account.trash = trash
    account.junk = junk
    client = _client(monkeypatch, account)

    ids_to_paths, paths_to_ids = client.folders()

    assert "@archive" not in ids_to_paths.values()
    assert "@archive" not in paths_to_ids


def test_folders_use_top_level_archive_when_no_distinguished_archive_exists(monkeypatch):
    client = _client(monkeypatch, _folder_account(distinguished_archive=False))

    ids_to_paths, paths_to_ids = client.folders()

    assert ids_to_paths["archive-id"] == "@archive"
    assert ids_to_paths["project-archive-id"] == "Projects/Archive"
    assert paths_to_ids["@archive"] == "archive-id"


def test_distinguished_archive_wins_over_a_top_level_name_match(monkeypatch):
    client = _client(monkeypatch, _folder_account(extra_top_level_archive=True))

    ids_to_paths, paths_to_ids = client.folders()

    assert ids_to_paths["archive-id"] == "@archive"
    assert ids_to_paths["custom-archive-id"] == "Archive"
    assert paths_to_ids["@archive"] == "archive-id"
    assert paths_to_ids["archive"] == "custom-archive-id"


@pytest.mark.parametrize("distinguished_archive", [False, True])
def test_ensure_folder_uses_physical_path_for_aliased_archive(monkeypatch, distinguished_archive):
    FakeMessages.next_id = 0
    monkeypatch.setattr(ews, "Messages", FakeMessages)
    client = _client(monkeypatch, _folder_account(distinguished_archive=distinguished_archive))

    assert client.ensure_folder("Archive") == "archive-id"
    assert FakeMessages.next_id == 0

    child_id = client.ensure_folder("Archive/2024")

    assert child_id == "created-1"
    assert client._folders_by_id[child_id].folder.parent_folder_id.id == "archive-id"
    assert client.folders()[0][child_id] == "Archive/2024"
    assert FakeMessages.next_id == 1


def test_connect_reconnect_and_close_use_ews_account_lifecycle(monkeypatch):
    first, second = FakeAccount(), FakeAccount()
    accounts = iter((first, second))
    released = []
    monkeypatch.setattr(ews, "make_ews_account", lambda _endpoint: next(accounts))
    monkeypatch.setattr(ews, "release_ews_account", released.append)
    client = EwsSettingsClient(Endpoint("ews_settings"))

    assert client.connect() is client
    assert client.reconnect() is client
    client.close()

    assert released == [first, second]
