"""One-way Exchange Web Services mail source."""

import datetime as dt
import hashlib
import logging
from dataclasses import dataclass

from exchangelib import ExtendedProperty, Message
from exchangelib.errors import ErrorFolderNotFound, ErrorItemNotFound
from exchangelib.fields import InvalidField

from emailsync.connectors.ews import call_ews, make_ews_account, release_ews_account
from emailsync.mail.fingerprint import addresses, match_key, normalize_message_id
from emailsync.mail.folders import Folder, map_source_folder
from emailsync.mail.source import MessageMeta, Scope, SourceState

logger = logging.getLogger(__name__)


class FlagStatus(ExtendedProperty):
    property_tag = 0x1090
    property_type = "Integer"


try:
    Message.get_field_by_fieldname("ews_flag_status")
except InvalidField:
    Message.register("ews_flag_status", FlagStatus)


_LIST_FIELDS = (
    "id",
    "changekey",
    "is_read",
    "is_draft",
    "ews_flag_status",
    "datetime_received",
    "datetime_sent",
    "size",
    "subject",
    "message_id",
    "author",
    "sender",
    "to_recipients",
)
_SPECIAL_FOLDERS = {
    "inbox": ("inbox", None),
    "sent": ("sent", "\\Sent"),
    "trash": ("trash", "\\Trash"),
    "junk": ("junk", "\\Junk"),
    "drafts": ("drafts", "\\Drafts"),
    "archive": ("archive", "\\Archive"),
}
_SPECIAL_FLAGS = {
    "sent": "\\Sent",
    "trash": "\\Trash",
    "junk": "\\Junk",
    "drafts": "\\Drafts",
    "archive": "\\Archive",
}
_MAX_UID = (1 << 63) - 1


def _stable_int(value, bits):
    digest = hashlib.sha256(str(value).encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") & ((1 << bits) - 1)) or 1


def _mailbox_address(mailbox):
    if mailbox is None:
        return ""
    if isinstance(mailbox, str):
        return mailbox
    return str(getattr(mailbox, "email_address", None) or getattr(mailbox, "mailbox", None) or "")


def _addresses(value):
    if value is None:
        return []
    mailboxes = value if isinstance(value, (tuple, list)) else [value]
    return addresses(", ".join(filter(None, (_mailbox_address(item) for item in mailboxes))))


def _timestamp(value):
    if not isinstance(value, dt.datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return int(value.timestamp())


def _flagged(item):
    flag = getattr(item, "flag", None)
    status = getattr(flag, "status", flag)
    if status is not None:
        return str(status).casefold() == "flagged"
    return getattr(item, "ews_flag_status", None) == 2


@dataclass(frozen=True)
class _ListedItem:
    uid: int
    item_id: str
    changekey: str | None
    meta: MessageMeta


class EwsSource:
    def __init__(self, endpoint, options):
        self.endpoint = endpoint
        self.options = options
        self.account = None
        self.cache = None
        self.on_log = None
        self._folders_by_name = {}
        self._listed_by_scope = {}

    def connect(self):
        if self.account is not None:
            self.close()
        self.account = call_ews(make_ews_account, self.endpoint)

    def close(self):
        try:
            if self.account is not None:
                release_ews_account(self.account)
        finally:
            self.account = None
            self._folders_by_name.clear()
            self._listed_by_scope.clear()

    def reconnect(self):
        self.close()
        self.connect()

    def _account(self):
        if self.account is None:
            self.connect()
        return self.account

    def _distinguished_folder_ids(self):
        account = self._account()
        found = {}
        for role, (attribute, _flag) in _SPECIAL_FOLDERS.items():
            try:
                folder = call_ews(getattr, account, attribute)
            except (AttributeError, ErrorFolderNotFound, ErrorItemNotFound):
                continue
            if folder is not None and getattr(folder, "id", None):
                found[str(folder.id)] = role
        return found

    def folders(self):
        account = self._account()
        root = call_ews(lambda: account.msg_folder_root)
        folders = call_ews(lambda: list(root.walk()))
        by_id = {str(folder.id): folder for folder in folders if getattr(folder, "id", None)}
        root_id = str(getattr(root, "id", ""))
        distinguished = self._distinguished_folder_ids()

        def full_path(folder):
            names = []
            current = folder
            seen = set()
            while current is not None and str(getattr(current, "id", "")) not in seen:
                current_id = str(getattr(current, "id", ""))
                seen.add(current_id)
                name = str(getattr(current, "name", "") or "").replace("/", "_")
                if distinguished.get(current_id) == "inbox":
                    name = "INBOX"
                if name:
                    names.append(name)
                parent_ref = getattr(current, "parent_folder_id", None)
                parent_id = str(getattr(parent_ref, "id", "") or "")
                if not parent_id or parent_id == root_id:
                    break
                current = by_id.get(parent_id)
            return "/".join(reversed(names))

        result = []
        self._folders_by_name = {}
        for folder in folders:
            folder_class = getattr(folder, "folder_class", None)
            if folder_class is not None and not str(folder_class).startswith("IPF.Note"):
                continue
            folder_id = str(getattr(folder, "id", ""))
            role = distinguished.get(folder_id)
            name = full_path(folder)
            flags = []
            if role == "inbox":
                name = "INBOX"
            elif role in _SPECIAL_FLAGS:
                flags.append(_SPECIAL_FLAGS[role])
            elif name.rsplit("/", 1)[-1].casefold() in ("archive", "archives"):
                flags.append("\\Archive")
            entry = Folder(name=name, delimiter="/", flags=tuple(flags))
            result.append(entry)
            self._folders_by_name[name] = folder
        return result

    def scopes(self):
        result = []
        for folder in self.folders():
            target = map_source_folder(folder, self.options)
            if self.options.two_way and folder.role == "trash" and target is None:
                target = "@trash"
            if target:
                result.append(Scope(name=folder.name, target=target))
        return result

    def open_scope(self, scope):
        if scope.name not in self._folders_by_name:
            self.folders()
        folder = self._folders_by_name.get(scope.name)
        if folder is None:
            return 0, []
        folder_id = str(folder.id)
        validity = _stable_int(folder_id, 31)
        query = call_ews(lambda: folder.all().only(*_LIST_FIELDS))
        if hasattr(query, "page_size"):
            query.page_size = 500
        since = dt.date.fromisoformat(self.options.since) if self.options.since else None
        listed = {}
        ids = {}
        used_uids = {}
        item_errors = []
        for item in call_ews(lambda: list(query)):
            if isinstance(item, Exception):
                item_errors.append(item)
                continue
            if not hasattr(item, "mime_content"):
                continue
            received = getattr(item, "datetime_received", None)
            if since and isinstance(received, dt.datetime) and received.date() < since:
                continue
            item_id = str(getattr(item, "id", "") or "")
            if not item_id:
                continue
            uid = _stable_int(item_id, 63) or 1
            while uid in used_uids and used_uids[uid] != item_id:
                uid = (uid + 1) & _MAX_UID or 1
            used_uids[uid] = item_id
            sender = getattr(item, "author", None) or getattr(item, "sender", None)
            from_addresses = _addresses(sender)
            to_addresses = _addresses(getattr(item, "to_recipients", None))
            subject = str(getattr(item, "subject", None) or "")
            message_id = normalize_message_id(getattr(item, "message_id", None))
            meta = MessageMeta(
                uid=uid,
                key=match_key(
                    message_id,
                    _timestamp(getattr(item, "datetime_sent", None)),
                    from_addresses,
                    to_addresses,
                    subject,
                ),
                targets=[scope.target] if scope.target else [],
                flags=tuple(
                    flag
                    for flag, enabled in (
                        ("\\Seen", bool(getattr(item, "is_read", False))),
                        ("\\Flagged", _flagged(item)),
                        ("\\Draft", bool(getattr(item, "is_draft", False))),
                    )
                    if enabled
                ),
                internaldate=received,
                size=int(getattr(item, "size", 0) or 0),
                subject=subject,
            )
            item_key = (item_id, getattr(item, "changekey", None))
            listed[uid] = _ListedItem(uid, item_id, item_key[1], meta)
            ids[uid] = item_key
        if item_errors:
            message = f"Skipped {len(item_errors)} EWS items in folder {scope.name}: {item_errors[0]}"
            if self.on_log is not None:
                self.on_log(message, "warning")
            else:
                logger.warning(message)
        self._listed_by_scope[scope.name] = listed
        scope.source_data["ews_items_by_uid"] = ids
        return validity, list(listed)

    def ensure_scope(self, _scope):
        return None

    def fetch_meta(self, scope, uids):
        listed = self._listed_by_scope.get(scope.name, {})
        return {uid: listed[uid].meta for uid in uids if uid in listed}

    def fetch_state(self, scope, uids):
        listed = self._listed_by_scope.get(scope.name, {})
        return {
            uid: SourceState(listed[uid].meta.flags, listed[uid].meta.targets)
            for uid in uids
            if uid in listed
        }

    def fetch_bodies(self, scope, uids):
        account = self._account()
        ids_by_uid = scope.source_data.get("ews_items_by_uid", {})
        uid_by_id = {item_id: uid for uid, (item_id, _changekey) in ids_by_uid.items()}
        result = {}
        selected = [uid for uid in uids if uid in ids_by_uid]
        for offset in range(0, len(selected), 50):
            batch_uids = selected[offset : offset + 50]
            batch_ids = [ids_by_uid[uid] for uid in batch_uids]
            try:
                items = call_ews(
                    lambda batch_ids=batch_ids: list(
                        account.fetch(ids=batch_ids, only_fields=["mime_content"])
                    )
                )
            except ErrorItemNotFound:
                items = []
                for _uid, item_id in zip(batch_uids, batch_ids, strict=True):
                    try:
                        fetched = call_ews(
                            lambda item_id=item_id: list(
                                account.fetch(ids=[item_id], only_fields=["mime_content"])
                            )
                        )
                    except ErrorItemNotFound:
                        continue
                    items.extend(fetched)
            for item in items:
                if isinstance(item, ErrorItemNotFound):
                    continue
                item_id = str(getattr(item, "id", "") or "")
                uid = uid_by_id.get(item_id)
                body = getattr(item, "mime_content", None)
                if uid is not None and body is not None:
                    result[uid] = bytes(body)
        return result

    def trash_folder(self):
        return next((folder.name for folder in self.folders() if folder.role == "trash"), None)

    def has_message(self, _folder, _key):
        return None


EwsMailSource = EwsSource
