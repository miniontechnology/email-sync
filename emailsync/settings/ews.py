"""Exchange Web Services settings client."""

import logging
from datetime import UTC, datetime

from exchangelib import EWSDateTime, EWSTimeZone
from exchangelib.errors import ErrorOutlookRuleBlobExists
from exchangelib.folders import Messages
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
    Rule,
    WithinDateRange,
    WithinSizeRange,
)
from exchangelib.services import CreateInboxRule, DeleteInboxRule, SetInboxRule
from exchangelib.settings import OofSettings
from exchangelib.util import add_xml_child, create_element, set_xml_value

from emailsync.connectors.ews import call_ews, make_ews_account, release_ews_account
from emailsync.dav.graph_convert import tz_for
from emailsync.errors import PermanentError
from emailsync.mail.ews_folders import walk_ews_folders

_MAX_GRAPH_SIZE_KB = 2147483647

_CONDITION_FIELDS = {
    "categories": "categories",
    "contains_body_strings": "bodyContains",
    "contains_header_strings": "headerContains",
    "contains_recipient_strings": "recipientContains",
    "contains_sender_strings": "senderContains",
    "contains_subject_or_body_strings": "bodyOrSubjectContains",
    "contains_subject_strings": "subjectContains",
    "flagged_for_action": "messageActionFlag",
    "from_addresses": "fromAddresses",
    "from_connected_accounts": "fromConnectedAccounts",
    "has_attachments": "hasAttachments",
    "importance": "importance",
    "is_approval_request": "isApprovalRequest",
    "is_automatic_forward": "isAutomaticForward",
    "is_automatic_reply": "isAutomaticReply",
    "is_encrypted": "isEncrypted",
    "is_meeting_request": "isMeetingRequest",
    "is_meeting_response": "isMeetingResponse",
    "is_ndr": "isNonDeliveryReport",
    "is_permission_controlled": "isPermissionControlled",
    "is_read_receipt": "isReadReceipt",
    "is_signed": "isSigned",
    "is_voicemail": "isVoicemail",
    "item_classes": "itemClasses",
    "message_classifications": "messageClassifications",
    "not_sent_to_me": "notSentToMe",
    "sent_cc_me": "sentCcMe",
    "sent_only_to_me": "sentOnlyToMe",
    "sent_to_addresses": "sentToAddresses",
    "sent_to_me": "sentToMe",
    "sent_to_or_cc_me": "sentToOrCcMe",
    "sensitivity": "sensitivity",
    "within_date_range": "withinDateRange",
    "within_size_range": "withinSizeRange",
}
EWS_ONLY_CONDITION_KEYS = frozenset(
    {
        "fromConnectedAccounts",
        "itemClasses",
        "messageClassifications",
        "withinDateRange",
    }
)

_ACTION_FIELDS = {
    "assign_categories": "assignCategories",
    "copy_to_folder": "copyToFolder",
    "delete": "delete",
    "forward_as_attachment_to_recipients": "forwardAsAttachmentTo",
    "forward_to_recipients": "forwardTo",
    "mark_importance": "markImportance",
    "mark_as_read": "markAsRead",
    "move_to_folder": "moveToFolder",
    "permanent_delete": "permanentDelete",
    "redirect_to_recipients": "redirectTo",
    "send_sms_alert_to_recipients": "sendSmsAlertTo",
    "server_reply_with_message": "serverReplyWithMessage",
    "stop_processing_rules": "stopProcessingRules",
}
_ADDRESS_CONDITIONS = {"fromAddresses", "sentToAddresses"}
_ADDRESS_ACTIONS = {
    "forwardAsAttachmentTo",
    "forwardTo",
    "redirectTo",
    "sendSmsAlertTo",
}
_DISTINGUISHED_FOLDER_ROLES = {
    "inbox": ("inbox", "@inbox"),
    "deleteditems": ("trash", "@trash"),
    "junkemail": ("junk", "@junk"),
    "archive": ("archive", "@archive"),
}
_OOF_STATE_TO_STATUS = {
    "disabled": "disabled",
    "enabled": "alwaysEnabled",
    "scheduled": "scheduled",
}
_OOF_STATUS_TO_STATE = {
    "disabled": OofSettings.DISABLED,
    "alwaysenabled": OofSettings.ENABLED,
    "scheduled": OofSettings.SCHEDULED,
}
_OOF_AUDIENCE_TO_STATUS = {
    "none": "none",
    "known": "contactsOnly",
    "all": "all",
}
_OOF_STATUS_TO_AUDIENCE = {
    "none": "None",
    "contactsonly": "Known",
    "all": "All",
}
_OUTLOOK_RULE_BLOB_ERROR = (
    "This mailbox has Outlook client-side rules that Exchange would delete if server rules were changed; "
    "remove or convert them in Outlook first."
)


class _MailboxInboxRuleService:
    def get_payload(self, rule, remove_outlook_rule_blob=False):
        payload = create_element("m:UpdateInboxRules")
        add_xml_child(payload, "m:MailboxSmtpAddress", self.account.primary_smtp_address)
        add_xml_child(payload, "m:RemoveOutlookRuleBlob", remove_outlook_rule_blob)
        operations = self._get_operation(rule)
        set_xml_value(payload, operations, version=self.account.version)
        return payload


class EwsCreateInboxRule(_MailboxInboxRuleService, CreateInboxRule):
    pass


class EwsSetInboxRule(_MailboxInboxRuleService, SetInboxRule):
    pass


class EwsDeleteInboxRule(_MailboxInboxRuleService, DeleteInboxRule):
    pass


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _date_to_graph(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=EWSTimeZone("UTC"))
    value = value.astimezone(EWSTimeZone("UTC"))
    timespec = "microseconds" if value.microsecond else "seconds"
    return {
        "dateTime": value.replace(tzinfo=None).isoformat(timespec=timespec),
        "timeZone": "UTC",
    }


def _date_to_iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=EWSTimeZone("UTC"))
    value = value.astimezone(EWSTimeZone("UTC"))
    timespec = "microseconds" if value.microsecond else "seconds"
    return value.isoformat(timespec=timespec).replace("+00:00", "Z")


def _date_from_graph(value):
    if not isinstance(value, dict) or not value.get("dateTime"):
        raise PermanentError("Exchange scheduled replies need a date and time.")
    parsed = datetime.fromisoformat(str(value["dateTime"]).replace("Z", "+00:00"))
    zone = tz_for(value.get("timeZone") or "UTC")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return EWSDateTime.from_datetime(parsed.astimezone(UTC))


def _date_from_iso(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return EWSDateTime.from_datetime(parsed.astimezone(UTC))


def _address_to_graph(value):
    return {
        "emailAddress": {
            "address": getattr(value, "email_address", None),
            "name": getattr(value, "name", None),
        }
    }


def _address_from_graph(value):
    if isinstance(value, dict):
        address = value.get("emailAddress", value)
        if not isinstance(address, dict):
            raise PermanentError("Exchange rule address is invalid.")
        return Address(
            email_address=address.get("address"),
            name=address.get("name"),
        )
    return Address(email_address=str(value))


def _folder_id_from_action(value):
    if value is None:
        return None
    folder_id = getattr(value, "folder_id", None)
    if folder_id is not None and getattr(folder_id, "id", None):
        return str(folder_id.id)
    distinguished_folder_id = getattr(value, "distinguished_folder_id", None)
    if distinguished_folder_id is not None and getattr(distinguished_folder_id, "id", None):
        return str(distinguished_folder_id.id).casefold()
    if getattr(value, "id", None):
        return str(value.id)
    return None


def _condition_to_graph(condition):
    result = {}
    for ews_name, graph_name in _CONDITION_FIELDS.items():
        value = getattr(condition, ews_name, None)
        if value is None:
            continue
        if graph_name in _ADDRESS_CONDITIONS:
            value = [_address_to_graph(item) for item in _as_list(value)]
        elif graph_name == "withinSizeRange":
            result[graph_name] = {
                "minimumSize": 0 if value.minimum_size is None else value.minimum_size,
                "maximumSize": (_MAX_GRAPH_SIZE_KB if value.maximum_size is None else value.maximum_size),
            }
            continue
        elif graph_name == "withinDateRange":
            result[graph_name] = {
                "startDateTime": _date_to_iso(value.start_date_time),
                "endDateTime": _date_to_iso(value.end_date_time),
            }
            continue
        elif graph_name in ("importance", "sensitivity"):
            value = str(value).lower()
        elif isinstance(value, (list, tuple)):
            value = list(value)
        result[graph_name] = value
    return result


def _condition_from_graph(condition, *, exception=False):
    if not isinstance(condition, dict):
        raise PermanentError("Exchange rule conditions must be an object.")
    graph_to_ews = {graph_name: ews_name for ews_name, graph_name in _CONDITION_FIELDS.items()}
    values = {}
    for graph_name, value in condition.items():
        if (
            str(graph_name).startswith("@odata.")
            or value is None
            or value == ""
            or value == []
            or value == {}
        ):
            continue
        ews_name = graph_to_ews.get(graph_name)
        if ews_name is None:
            if not value:
                continue
            raise PermanentError(f"Exchange does not support rule predicate {graph_name!r}.")
        if graph_name in _ADDRESS_CONDITIONS:
            values[ews_name] = [_address_from_graph(item) for item in _as_list(value)]
        elif graph_name == "withinSizeRange":
            if not isinstance(value, dict):
                raise PermanentError("Exchange rule size range must be an object.")
            values[ews_name] = WithinSizeRange(
                minimum_size=value.get("minimumSize", 0),
                maximum_size=value.get("maximumSize", _MAX_GRAPH_SIZE_KB),
            )
        elif graph_name == "withinDateRange":
            if not isinstance(value, dict):
                raise PermanentError("Exchange rule date range must be an object.")
            values[ews_name] = WithinDateRange(
                start_date_time=_date_from_iso(value["startDateTime"]),
                end_date_time=_date_from_iso(value["endDateTime"]),
            )
        elif graph_name in ("importance", "sensitivity"):
            values[ews_name] = str(value).title()
        elif isinstance(value, list):
            values[ews_name] = value
        elif graph_name in {
            "bodyContains",
            "headerContains",
            "recipientContains",
            "senderContains",
            "bodyOrSubjectContains",
            "subjectContains",
            "categories",
            "fromConnectedAccounts",
            "itemClasses",
            "messageClassifications",
        }:
            values[ews_name] = _as_list(value)
        else:
            values[ews_name] = value
    return Exceptions(**values) if exception else Conditions(**values)


def _action_to_graph(action):
    result = {}
    for ews_name, graph_name in _ACTION_FIELDS.items():
        value = getattr(action, ews_name, None)
        if value is None:
            continue
        if graph_name in ("copyToFolder", "moveToFolder"):
            value = _folder_id_from_action(value)
            if value is None:
                continue
        elif graph_name in _ADDRESS_ACTIONS:
            value = [_address_to_graph(item) for item in _as_list(value)]
        elif graph_name == "serverReplyWithMessage":
            value = getattr(value, "id", None)
            if value is None:
                continue
            value = str(value)
        elif graph_name == "markImportance":
            value = str(value).lower()
        elif isinstance(value, (list, tuple)):
            value = list(value)
        result[graph_name] = value
    return result


def _action_from_graph(action):
    if not isinstance(action, dict):
        raise PermanentError("Exchange rule actions must be an object.")
    graph_to_ews = {graph_name: ews_name for ews_name, graph_name in _ACTION_FIELDS.items()}
    values = {}
    for graph_name, value in action.items():
        if (
            str(graph_name).startswith("@odata.")
            or value is None
            or value is False
            or value == ""
            or value == []
            or value == {}
        ):
            continue
        ews_name = graph_to_ews.get(graph_name)
        if ews_name is None:
            if not value:
                continue
            raise PermanentError(f"Exchange does not support rule action {graph_name!r}.")
        if graph_name in ("copyToFolder", "moveToFolder"):
            folder_id = FolderId(id=str(value))
            value = (
                CopyToFolder(folder_id=folder_id)
                if graph_name == "copyToFolder"
                else MoveToFolder(folder_id=folder_id)
            )
        elif graph_name in _ADDRESS_ACTIONS:
            value = [_address_from_graph(item) for item in _as_list(value)]
        elif graph_name == "serverReplyWithMessage":
            value = ItemId(id=str(value))
        elif graph_name == "markImportance":
            value = str(value).title()
        elif graph_name == "assignCategories":
            value = _as_list(value)
        values[ews_name] = value
    return EwsActions(**values)


def _rule_to_graph(rule):
    return {
        "id": str(rule.id) if rule.id is not None else None,
        "displayName": rule.display_name,
        "sequence": rule.priority,
        "isEnabled": bool(rule.is_enabled),
        "isReadOnly": bool(rule.is_not_supported),
        "hasError": bool(rule.is_in_error),
        "conditions": _condition_to_graph(rule.conditions) if rule.conditions is not None else {},
        "exceptions": _condition_to_graph(rule.exceptions) if rule.exceptions is not None else {},
        "actions": _action_to_graph(rule.actions) if rule.actions is not None else {},
    }


def _rule_from_graph(rule, existing=None):
    merged = _rule_to_graph(existing) if existing is not None else {}
    merged.update(rule)
    sequence = merged.get("sequence", 1)
    return Rule(
        id=getattr(existing, "id", merged.get("id")),
        display_name=str(merged.get("displayName") or ""),
        priority=int(1 if sequence is None else sequence),
        is_enabled=bool(merged.get("isEnabled", True)),
        is_not_supported=bool(merged.get("isReadOnly", False)),
        is_in_error=bool(merged.get("hasError", False)),
        conditions=_condition_from_graph(merged.get("conditions") or {}),
        exceptions=_condition_from_graph(merged.get("exceptions") or {}, exception=True),
        actions=_action_from_graph(merged.get("actions") or {}),
    )


class EwsSettingsClient:
    def __init__(self, endpoint, log=None):
        self.endpoint = endpoint
        self.log = log
        self.account = None
        self._folder_maps = None
        self._folder_entries = []

    def _log_info(self, message):
        if self.log is not None:
            self.log("info", message)
        else:
            logging.getLogger(__name__).info(message)

    def _account(self):
        if self.account is None:
            self.account = call_ews(make_ews_account, self.endpoint)
        return self.account

    def connect(self):
        self._account()
        self.rules()
        return self

    def reconnect(self):
        self.close()
        return self.connect()

    def close(self):
        account, self.account = self.account, None
        self._folder_maps = None
        self._folder_entries = []
        if account is not None:
            call_ews(release_ews_account, account)

    def rules(self):
        rules = call_ews(lambda: self._account().rules)
        return [_rule_to_graph(rule) for rule in rules]

    def _write_rule(self, service_class, rule):
        account = self._account()

        def write():
            try:
                return service_class(account=account).get(
                    rule=rule,
                    remove_outlook_rule_blob=False,
                )
            except ErrorOutlookRuleBlobExists as exc:
                raise PermanentError(_OUTLOOK_RULE_BLOB_ERROR) from exc

        return call_ews(write)

    def _saved_rule(self, rule_id):
        rule = next((item for item in self._account().rules if str(item.id) == str(rule_id)), None)
        if rule is None:
            raise PermanentError(f"Exchange inbox rule {rule_id!r} no longer exists.")
        return rule

    def _reread_rule(self, rule_id):
        saved = next((item for item in self.rules() if item.get("id") == str(rule_id)), None)
        if saved is None:
            raise PermanentError("Exchange did not return the saved inbox rule.")
        return saved

    def create_rule(self, body):
        account = self._account()
        rule = _rule_from_graph(body)
        existing_ids = {str(item.id) for item in call_ews(lambda: account.rules) if item.id is not None}
        self._write_rule(EwsCreateInboxRule, rule)
        desired = _rule_to_graph(rule)
        candidates = [
            item
            for item in call_ews(lambda: account.rules)
            if item.id is not None
            and str(item.id) not in existing_ids
            and item.display_name == desired["displayName"]
        ]
        if len(candidates) == 1:
            created = candidates[0]
        elif len(candidates) > 1:
            matching = [
                item
                for item in candidates
                if (stored := _rule_to_graph(item))["conditions"] == desired["conditions"]
                and stored["exceptions"] == desired["exceptions"]
                and stored["actions"] == desired["actions"]
            ]
            created = matching[0] if len(matching) == 1 else None
        else:
            created = None
        if created is None:
            raise PermanentError("Exchange did not return the saved inbox rule ID.")
        return _rule_to_graph(created)

    def update_rule(self, rule_id, body):
        rule = call_ews(self._saved_rule, rule_id)
        if set(body) <= {"sequence"}:
            rule.priority = int(body["sequence"])
        else:
            rule = _rule_from_graph(body, existing=rule)
        self._write_rule(EwsSetInboxRule, rule)
        return self._reread_rule(rule_id)

    def delete_rule(self, rule_id):
        rule = call_ews(self._saved_rule, rule_id)
        self._write_rule(EwsDeleteInboxRule, rule)
        return True

    def automatic_replies(self):
        setting = call_ews(lambda: self._account().oof_settings)
        state = str(setting.state or OofSettings.DISABLED).casefold()
        status = _OOF_STATE_TO_STATUS.get(state)
        if status is None:
            raise PermanentError(f"Unsupported Exchange automatic-reply state {setting.state!r}.")
        audience = str(setting.external_audience or "All").casefold()
        external_audience = _OOF_AUDIENCE_TO_STATUS.get(audience)
        if external_audience is None:
            raise PermanentError(f"Unsupported Exchange external audience {setting.external_audience!r}.")
        result = {
            "status": status,
            "externalAudience": external_audience,
            "internalReplyMessage": setting.internal_reply or "",
            "externalReplyMessage": setting.external_reply or "",
        }
        if status == "scheduled":
            start = _date_to_graph(setting.start)
            end = _date_to_graph(setting.end)
            if start is not None:
                result["scheduledStartDateTime"] = start
            if end is not None:
                result["scheduledEndDateTime"] = end
        return result

    def set_automatic_replies(self, setting):
        status = str(setting.get("status") or "disabled").casefold()
        state = _OOF_STATUS_TO_STATE.get(status)
        if state is None:
            raise PermanentError(f"Unsupported automatic-reply status {setting.get('status')!r}.")
        audience = str(setting.get("externalAudience") or "all").casefold()
        external_audience = _OOF_STATUS_TO_AUDIENCE.get(audience)
        if external_audience is None:
            raise PermanentError(f"Unsupported automatic-reply audience {setting.get('externalAudience')!r}.")
        internal_reply = setting.get("internalReplyMessage") or ""
        external_reply = setting.get("externalReplyMessage") or ""
        if state != OofSettings.DISABLED:
            if not internal_reply and not external_reply:
                internal_reply = external_reply = "I am away and will reply when I return."
                self._log_info("Both Exchange automatic-reply messages are empty; using default text.")
            elif not internal_reply:
                internal_reply = external_reply
            elif not external_reply:
                external_reply = internal_reply
                external_audience = "None"
                self._log_info(
                    "External Exchange automatic-reply message is empty; limiting replies to internal senders."
                )
        values = {
            "state": state,
            "external_audience": external_audience,
            "internal_reply": internal_reply,
            "external_reply": external_reply,
        }
        if state == OofSettings.SCHEDULED:
            values["start"] = _date_from_graph(setting.get("scheduledStartDateTime"))
            values["end"] = _date_from_graph(setting.get("scheduledEndDateTime"))
        call_ews(setattr, self._account(), "oof_settings", OofSettings(**values))
        return self.automatic_replies()

    def _load_folders(self):
        entries = call_ews(walk_ews_folders, self._account())
        ids_to_paths = {}
        paths_to_ids = {}
        role_ids = {}
        folders_by_id = {}
        has_distinguished_archive = any(entry.distinguished and entry.role == "archive" for entry in entries)
        top_level_archive = (
            next(
                (entry for entry in entries if entry.role == "archive" and "/" not in entry.name),
                None,
            )
            if not has_distinguished_archive
            else None
        )
        for entry in entries:
            folder_id = str(getattr(entry.folder, "id", "") or "")
            if not folder_id:
                continue
            folders_by_id[folder_id] = entry
            role = entry.role
            special_role = (entry.distinguished and role in ("inbox", "trash", "junk", "archive")) or (
                entry is top_level_archive
            )
            path = f"@{role}" if special_role else entry.name
            if special_role:
                role_ids[role] = folder_id
            if path:
                ids_to_paths[folder_id] = path
                paths_to_ids[path.casefold()] = folder_id
            if special_role and entry.name:
                paths_to_ids.setdefault(entry.name.casefold(), folder_id)
        for distinguished_id, (role, alias) in _DISTINGUISHED_FOLDER_ROLES.items():
            if folder_id := role_ids.get(role):
                ids_to_paths[distinguished_id] = alias
        self._folder_maps = ids_to_paths, paths_to_ids
        self._folder_entries = entries
        self._folders_by_id = folders_by_id
        return self._folder_maps

    def folders(self):
        if self._folder_maps is None:
            return self._load_folders()
        return self._folder_maps

    def ensure_folder(self, path):
        path = str(path or "").strip().strip("/")
        if not path:
            raise PermanentError("Exchange destination folder path is empty.")
        ids_to_paths, paths_to_ids = self.folders()
        path_key = path.casefold()
        if path_key.startswith("@"):
            folder_id = paths_to_ids.get(path_key)
            if folder_id:
                return folder_id
            raise PermanentError(f"Exchange special folder {path!r} is unavailable.")
        if path_key in paths_to_ids:
            return paths_to_ids[path_key]

        parts = [part.strip() for part in path.split("/") if part.strip()]
        if not parts:
            raise PermanentError("Exchange destination folder path is empty.")
        account = self._account()
        parent = call_ews(lambda: account.msg_folder_root)
        prefix = []
        if parts[0].casefold() == "inbox":
            parent = call_ews(lambda: account.inbox)
            prefix.append("INBOX")
            parts = parts[1:]
            if not parts:
                folder_id = paths_to_ids.get("@inbox")
                if not folder_id:
                    raise PermanentError("Exchange Inbox is unavailable.")
                return folder_id
        for part in parts:
            prefix.append(part)
            current_path = "/".join(prefix)
            existing_id = paths_to_ids.get(current_path.casefold())
            if existing_id:
                existing = self._folders_by_id.get(existing_id)
                if existing is None:
                    raise PermanentError(f"Exchange folder {current_path!r} could not be resolved.")
                parent = existing.folder
                continue
            folder = Messages(parent=parent, name=part)
            call_ews(folder.save)
            self._load_folders()
            ids_to_paths, paths_to_ids = self._folder_maps
            folder_id = paths_to_ids.get(current_path.casefold())
            if not folder_id:
                raise PermanentError(f"Exchange folder {current_path!r} could not be created.")
            parent_entry = self._folders_by_id.get(folder_id)
            if parent_entry is None:
                raise PermanentError(f"Exchange folder {current_path!r} could not be resolved.")
            parent = parent_entry.folder
        return folder_id
