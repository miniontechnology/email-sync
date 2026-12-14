"""One-way Exchange Web Services contacts and calendar destinations."""

import datetime as dt
import logging
from io import BytesIO
from urllib.parse import quote

from exchangelib import ExtendedProperty
from exchangelib.attachments import FileAttachment
from exchangelib.errors import ErrorIrresolvableConflict, ErrorItemNotFound
from exchangelib.ewsdatetime import EWSDateTime
from exchangelib.fields import InvalidField
from exchangelib.folders import Calendar, Contacts
from exchangelib.items import (
    NEVER_OVERWRITE,
    SEND_TO_NONE,
    CalendarItem,
    Contact,
    DistributionList,
)
from PIL import Image

from emailsync.connectors.ews import call_ews, make_ews_account, release_ews_account
from emailsync.dav.ews_convert import (
    _UTC,
    ews_contact_to_graph,
    graph_contact_to_ews,
    graph_event_to_ews,
)
from emailsync.dav.ews_folders import _id, walk_ews_folders
from emailsync.dav.ews_source import (
    CALENDAR_FIELDS,
    CONTACT_FIELDS,
    EwsDavSource,
    _fields_for_account,
)
from emailsync.dav.graph_convert import (
    contact_to_vcard,
    ics_to_graph_event,
    vcard_photo,
    vcard_to_graph_contact,
)
from emailsync.dav.graph_dest import MAX_CONTACT_PHOTO_BYTES, MAX_DEST_ATTACHMENT_BYTES
from emailsync.dav.graph_source import _unique_scopes
from emailsync.dav.source import _decode_objects
from emailsync.dav.vobjects import ensure_vcard_uid
from emailsync.errors import PermanentError

logger = logging.getLogger(__name__)

EMAILSYNC_PROPERTY_SET_ID = "6f0f4b7e-2f6b-4a8e-9d3c-5b1e7c2a9f41"
UID_PROPERTY_ID = f"String {{{EMAILSYNC_PROPERTY_SET_ID}}} Name EmailSyncUid"
PENDING_PROPERTY_ID = f"String {{{EMAILSYNC_PROPERTY_SET_ID}}} Name EmailSyncPending"


class EmailSyncUid(ExtendedProperty):
    property_set_id = EMAILSYNC_PROPERTY_SET_ID
    property_name = "EmailSyncUid"
    property_type = "String"


class EmailSyncPending(ExtendedProperty):
    property_set_id = EMAILSYNC_PROPERTY_SET_ID
    property_name = "EmailSyncPending"
    property_type = "String"


for _field_name, _item_cls, _property_cls in (
    ("ews_emailsync_uid", Contact, EmailSyncUid),
    ("ews_emailsync_pending", CalendarItem, EmailSyncPending),
):
    try:
        _item_cls.get_field_by_fieldname(_field_name)
    except InvalidField:
        _item_cls.register(_field_name, _property_cls)


def _raise(error):
    raise error


def _as_text(value):
    return "" if value is None else str(value)


def _is_conflict_error(exc):
    while exc is not None:
        if isinstance(exc, ErrorIrresolvableConflict):
            return True
        exc = exc.__cause__
    return False


class EwsDavDestinationBase:
    def __init__(self, endpoint, kind):
        if kind not in ("contacts", "calendars"):
            raise ValueError("kind must be contacts or calendars")
        self.endpoint = endpoint
        self.kind = kind
        self.home = f"ews://{kind}"
        self.account = None
        self.collections = []
        self.direct = False
        self._folders_by_id = {}
        self._folder_entries = []
        self._default_folder = None

    def connect(self):
        if self.account is not None:
            self.close()
        self.account = call_ews(make_ews_account, self.endpoint)
        try:
            self.refresh_folders()
        except BaseException:
            self.close()
            raise
        return self

    def reconnect(self):
        self.close()
        return self.connect()

    def close(self):
        account, self.account = self.account, None
        self.collections = []
        self._folders_by_id = {}
        self._folder_entries = []
        self._default_folder = None
        if account is not None:
            release_ews_account(account)

    def _account(self):
        if self.account is None:
            self.connect()
        return self.account

    def _folder_class(self):
        return Contacts if self.kind == "contacts" else Calendar

    def _default(self):
        if self._default_folder is None:
            folder_cls = self._folder_class()
            self._default_folder = call_ews(lambda: folder_cls.get_distinguished(self._account().root))
        return self._default_folder

    @staticmethod
    def _href(kind, folder_id):
        return f"ews://{kind}/{quote(str(folder_id), safe='')}"

    def refresh_folders(self):
        entries = walk_ews_folders(self._account(), self.kind)
        self._folder_entries = entries
        self._folders_by_id = {entry.id: entry.folder for entry in entries}
        scopes = []
        for entry in entries:
            folder = entry.folder
            scopes.append(
                (
                    entry.name,
                    {
                        "href": self._href(self.kind, entry.id),
                        "id": entry.id,
                        "folder_id": entry.id,
                        "folder_name": str(getattr(folder, "name", None) or ""),
                        "parent_id": _id(getattr(folder, "parent_folder_id", None)) or None,
                        "path_parts": tuple(entry.name.split(" › ")),
                        "displayname": entry.name,
                        "folder": folder,
                    },
                )
            )
        self.collections = [scope.collection for scope in _unique_scopes(scopes)]
        self._default_folder = None
        return self.collections

    def _folder(self, collection):
        folder_id = _id(collection.get("folder_id") or collection.get("id"))
        folder = self._folders_by_id.get(folder_id)
        if folder is None or getattr(folder, "account", self.account) is not self.account:
            self.refresh_folders()
            folder = self._folders_by_id.get(folder_id)
        if folder is None:
            raise PermanentError(f"EWS collection {collection.get('displayname')!r} no longer exists.")
        return folder

    def _collection_for_folder(self, folder_id, name):
        collection = next(
            (collection for collection in self.collections if collection["folder_id"] == folder_id),
            None,
        )
        if collection is None:
            self.refresh_folders()
            collection = next(
                (collection for collection in self.collections if collection["folder_id"] == folder_id),
                None,
            )
        if collection is None:
            raise PermanentError(f"Exchange collection {name!r} could not be found.")
        return collection

    def create_collection(self, name):
        if self.account is None:
            raise RuntimeError("EWS DAV destination is not connected")
        name = _as_text(name).strip()
        parts = [part.strip() for part in name.split(" › ")]
        if not parts or any(not part for part in parts):
            raise PermanentError("An EWS collection name cannot be empty.")
        default = self._default()
        default_name = str(getattr(default, "name", "") or "")
        if parts[0].casefold() == default_name.casefold():
            parent = default
            parent_path_parts = [default_name] if default_name else []
            parts = parts[1:]
        else:
            parent = self._account().msg_folder_root
            parent_path_parts = []
        if not parts:
            return self._collection_for_folder(
                _id(parent.id),
                " › ".join(parent_path_parts) or name,
            )

        target_folder_class = "ipf.contact" if self.kind == "contacts" else "ipf.appointment"
        folder_type = "address book" if self.kind == "contacts" else "calendar"
        for index, part in enumerate(parts):
            existing_folder = next(
                (
                    entry.folder
                    for entry in self._folder_entries
                    if _id(getattr(entry.folder, "parent_folder_id", None)) == _id(parent.id)
                    and str(getattr(entry.folder, "name", "")).casefold() == part.casefold()
                ),
                None,
            )
            if existing_folder is not None:
                parent = existing_folder
                parent_path_parts.append(str(getattr(existing_folder, "name", "") or part))
                continue
            children = call_ews(lambda parent=parent: list(parent.children))
            existing_folder = next(
                (
                    child
                    for child in children
                    if str(getattr(child, "name", "")).casefold() == part.casefold()
                ),
                None,
            )
            if existing_folder is not None:
                child_class = str(getattr(existing_folder, "folder_class", "") or "").casefold()
                if index == len(parts) - 1 and not child_class.startswith(target_folder_class):
                    parent_path = " › ".join(parent_path_parts) or "the mailbox root"
                    raise PermanentError(
                        f"An Exchange folder named {part!r} that isn't a {folder_type} already exists "
                        f"in {parent_path}; rename or map the collection to another name."
                    )
                parent = existing_folder
                parent_path_parts.append(str(getattr(existing_folder, "name", "") or part))
                continue
            folder = self._folder_class()(parent=parent, name=part)
            call_ews(folder.save)
            parent = folder
            parent_path_parts.append(str(getattr(folder, "name", "") or part))
            self.refresh_folders()
            parent = self._folders_by_id.get(_id(folder.id), folder)

        return self._collection_for_folder(_id(parent.id), name)

    def _listing(self, folder, fields, collection):
        query = call_ews(lambda: folder.all().only(*fields))
        if hasattr(query, "page_size"):
            query.page_size = 500
        listed = call_ews(lambda: list(query))
        errors = [item for item in listed if isinstance(item, Exception)]
        if errors:
            logger.warning(
                "EWS collection %s had %s item listing error(s); first error: %s",
                collection.get("displayname"),
                len(errors),
                errors[0],
            )
        return [item for item in listed if not isinstance(item, Exception)]

    def _fetch(self, ref, fields):
        values = call_ews(lambda: list(self._account().fetch(ids=[(ref, None)], only_fields=fields)))
        for item in values:
            if isinstance(item, Exception):
                call_ews(_raise, item)
            return item
        return None

    def _reader(self):
        reader = EwsDavSource(
            self.endpoint,
            self.kind,
            graph_contact_photos=False,
            graph_event_attachments=False,
        )
        reader.account = self._account()
        reader._folders_by_id = self._folders_by_id
        return reader

    def _contact_fields(self):
        return _fields_for_account(CONTACT_FIELDS, self._account()) + ("ews_emailsync_uid",)

    def _calendar_fields(self):
        return _fields_for_account(CALENDAR_FIELDS, self._account()) + (
            "ews_emailsync_pending",
            "has_attachments",
        )


class EwsContactsDestination(EwsDavDestinationBase):
    def __init__(self, endpoint, kind="contacts"):
        if kind != "contacts":
            raise ValueError("EWS contacts destination only supports contacts")
        super().__init__(endpoint, kind)

    @staticmethod
    def _uid(contact):
        value = getattr(contact, "ews_emailsync_uid", None)
        return _as_text(value).strip() or _id(getattr(contact, "id", None))

    @staticmethod
    def _contact_vcard(contact, uid):
        mapped = ews_contact_to_graph(contact)
        mapped["id"] = uid
        return contact_to_vcard(mapped)

    def items(self, collection, strict=False):
        if self.account is None:
            raise RuntimeError("EWS contacts destination is not connected")
        folder = self._folder(collection)
        listed = self._listing(folder, self._contact_fields(), collection)
        result = []
        skipped = 0
        for contact in listed:
            if isinstance(contact, DistributionList) or not isinstance(contact, Contact):
                skipped += 1
                continue
            ref = _id(getattr(contact, "id", None))
            uid = self._uid(contact)
            if not ref or not uid:
                continue
            for item in _decode_objects(self._contact_vcard(contact, uid), "contacts"):
                item.uid = uid
                item.ref = ref
                item.etag = getattr(contact, "changekey", None)
                result.append(item)
        if skipped:
            logger.warning(
                "Skipping %s non-contact item(s) from EWS collection %s.",
                skipped,
                collection.get("displayname"),
            )
        return result

    def _upload_photo(self, item, ref, data):
        photo = vcard_photo(data)
        if photo is None:
            return
        content, content_type = photo
        if len(content) > MAX_CONTACT_PHOTO_BYTES:
            logger.warning("Skipping EWS contact photo over 4 MB for contact %s.", ref)
            return
        if _as_text(content_type).casefold() != "image/jpeg":
            try:
                with Image.open(BytesIO(content)) as image:
                    if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                        rgba = image.convert("RGBA")
                        rgb = Image.new("RGB", rgba.size, (255, 255, 255))
                        rgb.paste(rgba, mask=rgba.getchannel("A"))
                    else:
                        rgb = image.convert("RGB")
                    output = BytesIO()
                    rgb.save(output, format="JPEG", quality=90)
                    content = output.getvalue()
            except Exception as exc:
                logger.warning("EWS contact photo could not be converted to JPEG for %s: %s", ref, exc)
                return
        if len(content) > MAX_CONTACT_PHOTO_BYTES:
            logger.warning("Skipping EWS contact photo over 4 MB for contact %s.", ref)
            return
        try:
            if item.id:
                existing = self._fetch(ref, ("attachments",))
                if existing is not None:
                    old_photos = [
                        attachment
                        for attachment in getattr(existing, "attachments", None) or ()
                        if isinstance(attachment, FileAttachment) and attachment.is_contact_photo
                    ]
                    if old_photos:
                        call_ews(lambda: existing.detach(old_photos))
                    item.changekey = existing.changekey
            attachment = FileAttachment(
                name="ContactPhoto.jpg",
                content=content,
                content_type="image/jpeg",
                is_contact_photo=True,
            )
            call_ews(lambda: item.attach(attachment))
        except Exception as exc:
            logger.warning("EWS contact photo upload failed for contact %s: %s", ref, exc)

    def put(self, collection, filename, data):
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
        uid, normalized = ensure_vcard_uid(text)
        fields = graph_contact_to_ews(vcard_to_graph_contact(normalized.encode("utf-8")))
        fields["ews_emailsync_uid"] = uid
        item = Contact(account=self._account(), folder=self._folder(collection), **fields)
        call_ews(item.save)
        ref = _id(item.id)
        if not ref:
            raise PermanentError("EWS did not return an ID for the created contact.")
        self._upload_photo(item, ref, data)
        return ref

    def update(self, collection, ref, etag, data):
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
        uid, normalized = ensure_vcard_uid(text)
        fields = graph_contact_to_ews(vcard_to_graph_contact(normalized.encode("utf-8")))
        fields["ews_emailsync_uid"] = uid
        item = Contact(
            account=self._account(),
            folder=self._folder(collection),
            id=ref,
            changekey=etag,
            **fields,
        )
        try:
            call_ews(
                lambda: item.save(
                    update_fields=list(fields),
                    conflict_resolution=NEVER_OVERWRITE,
                )
            )
        except (ErrorItemNotFound, ErrorIrresolvableConflict):
            return False
        self._upload_photo(item, ref, data)
        return True

    def delete(self, ref, etag):
        item = Contact(account=self._account(), id=ref, changekey=etag)
        try:
            call_ews(item.delete)
        except ErrorItemNotFound:
            return False
        return True

    def get(self, ref):
        contact = self._fetch(ref, self._contact_fields())
        if contact is None:
            return None
        uid = self._uid(contact)
        return getattr(contact, "changekey", None), self._contact_vcard(contact, uid).encode("utf-8")


class EwsCalendarsDestination(EwsDavDestinationBase):
    _occurrence_fields = (
        "start",
        "end",
        "subject",
        "body",
        "location",
        "categories",
        "sensitivity",
        "legacy_free_busy_status",
        "reminder_is_set",
        "reminder_minutes_before_start",
        "is_all_day",
        "_start_timezone",
        "_end_timezone",
    )

    def __init__(self, endpoint, kind="calendars", preserve_attachments=False):
        if kind != "calendars":
            raise ValueError("EWS calendars destination only supports calendars")
        super().__init__(endpoint, kind)
        self.preserve_attachments = bool(preserve_attachments)
        self._pending = {}
        self._event_types = {}
        self._event_has_attachments = {}
        self._calendar_items = {}

    def close(self):
        super().close()
        self._pending.clear()
        self._event_types.clear()
        self._event_has_attachments.clear()
        self._calendar_items.clear()

    @staticmethod
    def _event_uid(event):
        return _as_text(getattr(event, "uid", None)).strip() or _id(getattr(event, "id", None))

    @staticmethod
    def _pending_value(event):
        value = getattr(event, "ews_emailsync_pending", None)
        return _as_text(value).strip() if value is not None else None

    def _calendar_item(self, event, reader=None):
        reader = reader or self._reader()
        item = reader._calendar_item(event)
        item.uid = self._event_uid(event)
        item.etag = getattr(event, "changekey", None)
        return item

    def items(self, collection, strict=False):
        if self.account is None:
            raise RuntimeError("EWS calendars destination is not connected")
        folder = self._folder(collection)
        listed = self._listing(folder, self._calendar_fields(), collection)
        records_by_uid = {}
        records = []
        for event in listed:
            ref = _id(getattr(event, "id", None))
            if not ref or str(getattr(event, "type", "")) not in ("Single", "RecurringMaster"):
                continue
            uid = self._event_uid(event)
            pending = self._pending_value(event)
            if pending in ("1", "2") and not _as_text(getattr(event, "uid", None)).strip():
                raise PermanentError("EWS marked a calendar event as pending without its native UID.")
            record = (event, uid, ref, pending)
            records.append(record)
            records_by_uid.setdefault(uid, []).append(record)

        visible_refs = set()
        for uid, uid_events in records_by_uid.items():
            visible = [record for record in uid_events if record[3] not in ("1", "2")]
            replacing = [record for record in uid_events if record[3] == "2"]
            incomplete = [record for record in uid_events if record[3] == "1"]
            pending = [(collection["folder_id"], record[2]) for record in incomplete]
            if visible:
                visible_refs.update(record[2] for record in visible)
                pending.extend((collection["folder_id"], record[2]) for record in replacing)
            elif replacing:
                visible_refs.add(replacing[0][2])
                pending.extend((collection["folder_id"], record[2]) for record in replacing[1:])
            if pending:
                tracked = self._pending.setdefault(uid, [])
                tracked.extend(value for value in pending if value not in tracked)

        result = []
        reader = self._reader()
        for event, _uid, ref, _pending in records:
            if ref not in visible_refs:
                continue
            self._event_types[ref] = str(getattr(event, "type", "") or "")
            self._event_has_attachments[ref] = bool(getattr(event, "has_attachments", False))
            item = self._calendar_item(event, reader)
            result.append(item)
        return result

    def _parse_event(self, data):
        body, overrides, exdates, attachments = ics_to_graph_event(data)
        decoded = list(_decode_objects(data, "calendars"))
        if not decoded:
            raise PermanentError("EWS calendar items need a UID.")
        uid = decoded[0].uid
        body["iCalUId"] = uid
        return uid, body, overrides, exdates, attachments

    def _clear_pending_for_uid(self, uid, folder_id):
        pending = list(self._pending.get(uid, ()))
        remaining = []
        for pending_folder_id, ref in pending:
            if pending_folder_id != folder_id:
                remaining.append((pending_folder_id, ref))
                continue
            folder = self._folders_by_id.get(pending_folder_id)
            if folder is None:
                continue
            item = CalendarItem(account=self._account(), folder=folder, id=ref)
            try:
                call_ews(lambda item=item: item.delete(send_meeting_cancellations=SEND_TO_NONE))
            except ErrorItemNotFound:
                pass
        if remaining:
            self._pending[uid] = remaining
        else:
            self._pending.pop(uid, None)

    def _save_pending(self, item, marker):
        item.ews_emailsync_pending = marker
        call_ews(
            lambda: item.save(
                update_fields=["ews_emailsync_pending"],
                conflict_resolution=NEVER_OVERWRITE,
                send_meeting_invitations=SEND_TO_NONE,
            )
        )

    def _upload_attachments(self, item, attachments, subject):
        for name, content_type, content in attachments:
            if len(content) > MAX_DEST_ATTACHMENT_BYTES:
                logger.warning(
                    "Skipping EWS event attachment %s for %s: file exceeds 150 MB.",
                    name,
                    subject or "Untitled event",
                )
                continue
            attachment = FileAttachment(
                name=name or "attachment",
                content_type=content_type or "application/octet-stream",
                content=content,
            )
            call_ews(lambda item=item, attachment=attachment: item.attach(attachment))

    @staticmethod
    def _occurrence_window(recurrence_id):
        if isinstance(recurrence_id, dt.date) and not isinstance(recurrence_id, dt.datetime):
            start = dt.datetime.combine(recurrence_id - dt.timedelta(days=1), dt.time.min, dt.UTC)
            end = dt.datetime.combine(recurrence_id + dt.timedelta(days=1), dt.time.min, dt.UTC)
        else:
            start = recurrence_id.astimezone(dt.UTC) - dt.timedelta(days=1)
            end = recurrence_id.astimezone(dt.UTC) + dt.timedelta(days=1)
        return EWSDateTime.from_datetime(start), EWSDateTime.from_datetime(end)

    @staticmethod
    def _matches_occurrence(occurrence, uid, recurrence_id, all_day):
        if str(getattr(occurrence, "type", "")) != "Occurrence":
            return False
        if _as_text(getattr(occurrence, "uid", None)).strip() != uid:
            return False
        start = getattr(occurrence, "original_start", None) or getattr(occurrence, "start", None)
        if start is None:
            return False
        if all_day:
            start = start.date() if isinstance(start, dt.datetime) else start
            recurrence_id = recurrence_id.date() if isinstance(recurrence_id, dt.datetime) else recurrence_id
            return start == recurrence_id
        if not isinstance(start, dt.datetime) or not isinstance(recurrence_id, dt.datetime):
            return False
        start_utc = start.astimezone(_UTC).replace(tzinfo=None, second=0, microsecond=0)
        recurrence_utc = recurrence_id.astimezone(_UTC).replace(tzinfo=None, second=0, microsecond=0)
        return start_utc == recurrence_utc

    def _find_occurrence(self, folder, uid, master_id, recurrence_id, all_day):
        start, end = self._occurrence_window(recurrence_id)
        occurrences = call_ews(lambda: list(folder.view(start=start, end=end)))
        for occurrence in occurrences:
            if isinstance(occurrence, Exception):
                call_ews(_raise, occurrence)
            if self._matches_occurrence(occurrence, uid, recurrence_id, all_day):
                master = call_ews(occurrence.recurring_master)
                call_ews(master.refresh)
                if _id(master.id) == _id(master_id):
                    return occurrence
        return None

    def _apply_occurrences(self, folder, uid, master_id, body, overrides, exdates):
        all_day = bool(body.get("isAllDay"))
        for recurrence_id in exdates:
            occurrence = self._find_occurrence(folder, uid, master_id, recurrence_id, all_day)
            if occurrence is None:
                logger.warning(
                    "EWS did not find an occurrence to delete for UID %s on %s.", uid, recurrence_id
                )
                continue
            call_ews(lambda occurrence=occurrence: occurrence.delete(send_meeting_cancellations=SEND_TO_NONE))
        for recurrence_id, override in overrides:
            occurrence = self._find_occurrence(folder, uid, master_id, recurrence_id, all_day)
            if occurrence is None:
                logger.warning(
                    "EWS did not find an occurrence to override for UID %s on %s.", uid, recurrence_id
                )
                continue
            fields = graph_event_to_ews(override)
            update_fields = [field for field in self._occurrence_fields if field in fields]
            item = CalendarItem(
                account=self._account(),
                folder=folder,
                id=occurrence.id,
                changekey=occurrence.changekey,
                **{field: fields[field] for field in update_fields},
            )
            call_ews(
                lambda item=item, update_fields=update_fields: item.save(
                    update_fields=update_fields,
                    conflict_resolution=NEVER_OVERWRITE,
                    send_meeting_invitations=SEND_TO_NONE,
                )
            )

    def _create(self, collection, data, final_pending="0"):
        uid, body, overrides, exdates, attachments = self._parse_event(data)
        folder_id = _id(collection.get("folder_id") or collection.get("id"))
        self._clear_pending_for_uid(uid, folder_id)
        recurring = bool(body.get("recurrence"))
        complex_write = recurring or bool(attachments) or final_pending == "2"
        fields = graph_event_to_ews(body)
        item = CalendarItem(account=self._account(), folder=self._folder(collection), **fields)
        if complex_write:
            item.ews_emailsync_pending = "1"
        try:
            call_ews(
                lambda: item.save(
                    send_meeting_invitations=SEND_TO_NONE,
                )
            )
            if not _id(item.id):
                raise PermanentError("EWS did not return an ID for the created calendar event.")
            if recurring:
                self._apply_occurrences(item.folder, uid, item.id, body, overrides, exdates)
            self._upload_attachments(item, attachments, body.get("subject"))
            if complex_write:
                current = self._fetch(_id(item.id), ())
                if current is not None:
                    item.changekey = current.changekey
                self._save_pending(item, final_pending)
        except BaseException:
            if _id(getattr(item, "id", None)):
                try:
                    call_ews(lambda: item.delete(send_meeting_cancellations=SEND_TO_NONE))
                except BaseException:
                    pass
            raise
        ref = _id(item.id)
        self._event_types[ref] = "RecurringMaster" if recurring else "Single"
        self._event_has_attachments[ref] = bool(attachments)
        if final_pending == "2":
            self._calendar_items[ref] = item
        return ref

    def put(self, collection, filename, data):
        return self._create(collection, data)

    def update(self, collection, ref, etag, data):
        uid, body, overrides, exdates, attachments = self._parse_event(data)
        existing_type = self._event_types.get(str(ref))
        if (
            not body.get("recurrence")
            and not overrides
            and not exdates
            and not attachments
            and existing_type == "Single"
            and (self.preserve_attachments or self._event_has_attachments.get(str(ref)) is False)
        ):
            fields = graph_event_to_ews(body)
            update_fields = [field for field in fields if field != "uid"]
            item = CalendarItem(
                account=self._account(),
                folder=self._folder(collection),
                id=ref,
                changekey=etag,
                **fields,
            )
            try:
                call_ews(
                    lambda: item.save(
                        update_fields=update_fields,
                        conflict_resolution=NEVER_OVERWRITE,
                        send_meeting_invitations=SEND_TO_NONE,
                    )
                )
            except Exception as exc:
                if isinstance(exc, ErrorItemNotFound) or _is_conflict_error(exc):
                    return False
                raise
            return True

        new_ref = self._create(collection, data, final_pending="2")
        old_item = CalendarItem(
            account=self._account(),
            folder=self._folder(collection),
            id=ref,
            changekey=etag,
        )
        try:
            call_ews(lambda: old_item.delete(send_meeting_cancellations=SEND_TO_NONE))
        except Exception as exc:
            if not isinstance(exc, ErrorItemNotFound) and not _is_conflict_error(exc):
                raise
            try:
                new_item = self._calendar_items.get(new_ref)
                if new_item is None:
                    new_item = CalendarItem(
                        account=self._account(),
                        folder=self._folder(collection),
                        id=new_ref,
                    )
                call_ews(lambda: new_item.delete(send_meeting_cancellations=SEND_TO_NONE))
            except BaseException:
                pass
            return False
        new_item = self._calendar_items.get(new_ref) or CalendarItem(
            account=self._account(),
            folder=self._folder(collection),
            id=new_ref,
        )
        self._save_pending(new_item, "0")
        self._event_types[new_ref] = "RecurringMaster" if body.get("recurrence") else "Single"
        self._calendar_items.pop(new_ref, None)
        return True

    def delete(self, ref, etag):
        item = CalendarItem(account=self._account(), id=ref, changekey=etag)
        try:
            call_ews(lambda: item.delete(send_meeting_cancellations=SEND_TO_NONE))
        except ErrorItemNotFound:
            return False
        return True

    def get(self, ref):
        event = self._fetch(ref, self._calendar_fields())
        if event is None:
            return None
        item = self._calendar_item(event)
        return item.etag, item.data
