"""One-way Exchange Web Services mail destination."""

import datetime as dt
import logging
import threading
from collections import defaultdict

from exchangelib import EWSDateTime, EWSTimeZone, Message
from exchangelib.errors import ErrorItemNotFound
from exchangelib.folders import Messages

from emailsync.connectors.ews import call_ews, make_ews_account, release_ews_account
from emailsync.errors import (
    AuthError,
    FatalError,
    PermanentError,
    RunStopped,
    SyncError,
    format_message_size,
    is_size_limit_error,
    wrap,
)
from emailsync.mail.dest import StateApplyResult
from emailsync.mail.ews_folders import EwsFolderEntry, walk_ews_folders
from emailsync.mail.fingerprint import key_from_ews
from emailsync.mail.folders import DEFAULT_ROLE_NAMES
from emailsync.mail.index import DestIndex
from emailsync.mail.state import StateChange, normalize_flags
from emailsync.options import Endpoint, Options

logger = logging.getLogger(__name__)

_INDEX_FIELDS = (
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


def _utc_ews_datetime(value):
    if value is None:
        return None
    if isinstance(value, EWSDateTime):
        return value.astimezone(EWSTimeZone("UTC"))
    if not isinstance(value, dt.datetime):
        raise PermanentError("EWS delivery time must be a datetime.")
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return EWSDateTime.from_datetime(value.astimezone(dt.UTC))


def _raise_exception(exc):
    raise exc


class EwsDest:
    index_mode = "lazy"
    cache = None
    can_remove = True

    def __init__(self, endpoint: Endpoint, options: Options):
        self.endpoint = endpoint
        self.options = options
        self.account = None
        self.folders: dict[str, EwsFolderEntry] = {}
        self._role_to_name: dict[str, str] = {}
        self._lock = threading.RLock()
        self.cache = None

    def connect(self) -> None:
        if self.account is not None:
            self.close()
        self.account = call_ews(make_ews_account, self.endpoint)
        try:
            self.refresh_folders()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self.account is not None:
                release_ews_account(self.account)
        finally:
            self.account = None
            self.folders.clear()
            self._role_to_name.clear()

    def reconnect(self) -> None:
        self.close()
        self.connect()

    def _account(self):
        if self.account is None:
            self.connect()
        return self.account

    def refresh_folders(self) -> None:
        entries = call_ews(walk_ews_folders, self._account())
        self.folders = {entry.name: entry for entry in entries}
        self._role_to_name = {}
        for entry in entries:
            if entry.role and entry.distinguished:
                self._role_to_name.setdefault(entry.role, entry.name)
        for entry in entries:
            if entry.role:
                self._role_to_name.setdefault(entry.role, entry.name)

    def _exists(self, name: str) -> str | None:
        if name.upper() == "INBOX":
            return next((folder_name for folder_name in self.folders if folder_name.upper() == "INBOX"), None)
        return name if name in self.folders else None

    def _create_with_parents(self, parts: list[str]) -> None:
        parent = call_ews(lambda: self._account().msg_folder_root)
        current_parts = []
        for part in parts:
            current_parts.append(part)
            current_name = "/".join(current_parts)
            existing = self._exists(current_name)
            if existing:
                parent = self.folders[existing].folder
                continue
            folder = Messages(parent=parent, name=part)
            call_ews(folder.save)
            self.refresh_folders()
            existing = self._exists(current_name)
            if existing is None:
                raise PermanentError(f"Destination folder {current_name!r} could not be created")
            parent = self.folders[existing].folder

    def resolve(self, target: str, create: bool = False) -> tuple[str, bool]:
        with self._lock:
            if target.startswith("@"):
                role = target[1:].casefold()
                if name := self._role_to_name.get(role):
                    return name, True
                parts = [DEFAULT_ROLE_NAMES.get(role, role.capitalize())]
            else:
                parts = [part.replace("/", "_") for part in target.split("/") if part]
                if not parts:
                    raise PermanentError(f"Invalid destination folder {target!r}")
                if parts[0].casefold() == "inbox":
                    parts[0] = "INBOX"
            name = "/".join(parts)
            existing = self._exists(name)
            if existing:
                return existing, True
            if not create:
                return name, False
            self._create_with_parents(parts)
            existing = self._exists(name)
            if existing is None:
                raise PermanentError(f"Destination folder {name!r} could not be created")
            return existing, True

    def index_folder(self, name: str, index: DestIndex) -> None:
        if index.is_indexed(name):
            return
        if name not in self.folders:
            self.refresh_folders()
        entry = self.folders.get(name)
        if entry is None:
            index.mark_indexed(name)
            return
        query = call_ews(lambda: entry.folder.all().only(*_INDEX_FIELDS))
        if hasattr(query, "page_size"):
            query.page_size = 500
        item_errors = []
        for item in call_ews(lambda: list(query)):
            if isinstance(item, Exception):
                item_errors.append(item)
                continue
            key = key_from_ews(item)
            item_id = str(getattr(item, "id", "") or "")
            flags = tuple(
                flag
                for flag, enabled in (
                    ("\\Seen", bool(getattr(item, "is_read", False))),
                    ("\\Flagged", getattr(item, "ews_flag_status", None) == 2),
                    ("\\Draft", bool(getattr(item, "is_draft", False))),
                    ("\\Answered", getattr(item, "ews_last_verb_executed", None) in (102, 103)),
                )
                if enabled
            )
            index.add(name, key)
            if item_id and (self.options.sync_flags_labels or self.options.two_way):
                index.add_ref(key, f"{name}:{item_id}", [name], flags)
        if item_errors:
            logger.warning("Skipped %d EWS items in folder %s: %s", len(item_errors), name, item_errors[0])
        index.mark_indexed(name)

    def index_all(self, index: DestIndex) -> None:
        self.refresh_folders()
        for entry in self.folders.values():
            if entry.selectable:
                self.index_folder(entry.name, index)

    def upload(
        self,
        raw: bytes,
        folders: list[str],
        flags,
        internaldate,
        key: str,
        index: DestIndex,
        done: dict[str, str] | None = None,
    ) -> str:
        del key, index
        done = done if done is not None else {}
        normalized = normalize_flags(flags)
        seen = "\\seen" in normalized
        draft = "\\draft" in normalized
        message_flags = (1 if seen else 0) | (0x8 if draft else 0)
        delivery_time = _utc_ews_datetime(internaldate) if internaldate is not None else None
        refs = []
        account = self._account()
        for name in folders:
            if name in done:
                refs.append(done[name])
                continue
            entry = self.folders.get(name)
            if entry is None:
                self.refresh_folders()
                entry = self.folders.get(name)
            if entry is None:
                self.reconnect()
                account = self._account()
                entry = self.folders.get(name)
            if entry is None:
                raise PermanentError(f"Destination folder {name!r} does not exist")
            kwargs = {
                "account": account,
                "folder": entry.folder,
                "mime_content": raw,
                "is_read": seen,
                "ews_message_flags": message_flags,
                "ews_flag_status": 2 if "\\flagged" in normalized else None,
                "ews_last_verb_executed": 102 if "\\answered" in normalized else None,
            }
            if delivery_time is not None:
                kwargs["ews_delivery_time"] = delivery_time
            item = Message(**kwargs)
            try:
                call_ews(item.save)
            except Exception as exc:
                if type(exc).__name__ == "ErrorMessageSizeExceeded" or is_size_limit_error(exc):
                    raise PermanentError(
                        "Destination rejected the message as too large "
                        f"({format_message_size(len(raw))}): {exc}"
                    ) from exc
                raise
            item_id = str(getattr(item, "id", "") or "")
            if not item_id:
                raise PermanentError("EWS did not return an ID for the created message")
            ref = f"{name}:{item_id}"
            done[name] = ref
            refs.append(ref)
        return ";".join(refs)

    @staticmethod
    def _parse_ref(ref: str) -> tuple[str, str]:
        try:
            folder, item_id = ref.rsplit(":", 1)
        except (AttributeError, ValueError):
            raise PermanentError("destination message reference is invalid") from None
        if not folder or not item_id:
            raise PermanentError("destination message reference is invalid")
        return folder, item_id

    def _fetch_item(self, ref: str, only_fields: list[str]):
        _folder, item_id = self._parse_ref(ref)
        try:
            items = call_ews(
                lambda: list(self._account().fetch(ids=[(item_id, None)], only_fields=only_fields))
            )
        except ErrorItemNotFound as exc:
            raise PermanentError("destination message disappeared") from exc
        for item in items:
            if isinstance(item, ErrorItemNotFound):
                continue
            if isinstance(item, Exception):
                call_ews(_raise_exception, item)
            return item
        raise PermanentError("destination message disappeared")

    def fetch_raw(self, ref: str) -> bytes:
        item = self._fetch_item(ref, ["mime_content"])
        raw = getattr(item, "mime_content", None)
        if raw is None:
            raise PermanentError("destination message disappeared")
        return bytes(raw)

    def fetch_internaldate(self, ref: str):
        item = self._fetch_item(ref, ["datetime_received"])
        return getattr(item, "datetime_received", None)

    @staticmethod
    def _record_error(change: StateChange, errors: dict[str, str | SyncError], exc: Exception) -> None:
        error = wrap(exc)
        if isinstance(error, RunStopped):
            raise error
        if isinstance(error, (AuthError, FatalError)):
            raise error from exc
        errors[change.source_key] = error

    def apply_state(self, changes: list[StateChange], retry) -> StateApplyResult:
        errors: dict[str, str | SyncError] = {}
        unsupported_flags = defaultdict(set)

        for change in changes:
            for copy, add, remove in change.flag_ops:
                additions = {str(flag).lower() for flag in add}
                removals = {str(flag).lower() for flag in remove}
                changed = additions | removals
                supported = changed & {"\\seen", "\\flagged", "\\answered"}
                unsupported = changed - supported
                if unsupported:
                    unsupported_flags[change.source_key].update(unsupported)
                if not supported or change.source_key in errors:
                    continue
                update_fields = []
                if "\\seen" in supported:
                    update_fields.append("is_read")
                if "\\flagged" in supported:
                    update_fields.append("ews_flag_status")
                if "\\answered" in supported:
                    update_fields.append("ews_last_verb_executed")

                def update_flags(copy=copy, additions=additions, update_fields=update_fields):
                    item = self._fetch_item(copy.ref, update_fields)
                    if "is_read" in update_fields:
                        item.is_read = "\\seen" in additions
                    if "ews_flag_status" in update_fields:
                        item.ews_flag_status = 2 if "\\flagged" in additions else None
                    if "ews_last_verb_executed" in update_fields:
                        item.ews_last_verb_executed = 102 if "\\answered" in additions else None
                    call_ews(item.save, update_fields=update_fields)

                try:
                    retry(update_flags)
                except (AuthError, FatalError):
                    raise
                except Exception as exc:
                    self._record_error(change, errors, exc)

        for change in changes:
            if change.source_key in errors or not change.add_folders:
                continue
            removing = set(change.remove_folders)
            source_copy = next(
                (copy for copy in change.copies if not (copy.folders and copy.folders <= removing)),
                change.copies[0] if change.copies else None,
            )
            if source_copy is None:
                errors[change.source_key] = "No unambiguous destination copy is available"
                continue
            try:
                for target in change.add_folders:

                    def add_copy(target=target, source_ref=source_copy.ref):
                        name, _exists = self.resolve(target, create=True)
                        item = self._fetch_item(source_ref, ["id"])
                        call_ews(item.copy, self.folders[name].folder)

                    retry(add_copy)
            except (AuthError, FatalError):
                raise
            except Exception as exc:
                self._record_error(change, errors, exc)

        for change in changes:
            if change.source_key in errors:
                continue
            for copy in change.copies:
                for target in change.remove_folders:
                    if target not in copy.folders:
                        continue
                    try:
                        source_folder, _item_id = self._parse_ref(copy.ref)
                        if source_folder != target:
                            continue

                        def remove_copy(copy=copy):
                            item = self._fetch_item(copy.ref, ["id"])
                            call_ews(item.soft_delete)

                        retry(remove_copy)
                    except (AuthError, FatalError):
                        raise
                    except Exception as exc:
                        self._record_error(change, errors, exc)
                        break
                if change.source_key in errors:
                    break

        return StateApplyResult(errors, unsupported_flags)

    def to_trash(self, copies: list) -> int:
        account = self._account()
        trash = call_ews(lambda: account.trash)
        if trash is None:
            raise PermanentError("EWS trash folder is not available")
        trash_id = str(getattr(trash, "id", "") or "")
        trash_name = self._role_to_name.get("trash")
        moved = 0
        for copy in copies:
            folder_name, _item_id = self._parse_ref(copy.ref)
            entry = self.folders.get(folder_name)
            if folder_name == trash_name or (entry and str(getattr(entry.folder, "id", "")) == trash_id):
                continue

            def move_one(copy=copy):
                item = self._fetch_item(copy.ref, ["id"])
                call_ews(item.move, trash)

            move_one()
            moved += 1
        return moved
