"""Read-only Exchange Web Services contacts and calendar source."""

import logging
from urllib.parse import quote, unquote

from exchangelib import ExtendedProperty
from exchangelib.attachments import FileAttachment
from exchangelib.errors import ErrorItemNotFound
from exchangelib.fields import InvalidField
from exchangelib.items import CalendarItem, Contact, DistributionList
from exchangelib.version import EXCHANGE_2013

from emailsync.connectors.ews import call_ews, make_ews_account, release_ews_account
from emailsync.dav.ews_convert import ews_contact_to_graph, ews_event_to_graph
from emailsync.dav.graph_convert import (
    GRAPH_ATTACHMENT_PREFIX,
    add_vcard_photo,
    contact_to_vcard,
    event_to_ics,
    graph_attachment_placeholders,
    replace_graph_attachment_placeholders,
)
from emailsync.dav.graph_source import MAX_ATTACHMENT_BYTES, _unique_scopes
from emailsync.dav.source import _decode_objects
from emailsync.errors import PermanentError

logger = logging.getLogger(__name__)


class AppointmentStartWhole(ExtendedProperty):
    distinguished_property_set_id = "Appointment"
    property_id = 0x820D
    property_type = "SystemTime"


class AppointmentEndWhole(ExtendedProperty):
    distinguished_property_set_id = "Appointment"
    property_id = 0x820E
    property_type = "SystemTime"


for _field_name, _property_cls in (
    ("ews_appointment_start_whole", AppointmentStartWhole),
    ("ews_appointment_end_whole", AppointmentEndWhole),
):
    try:
        CalendarItem.get_field_by_fieldname(_field_name)
    except InvalidField:
        CalendarItem.register(_field_name, _property_cls)


CONTACT_FIELDS = (
    "id",
    "changekey",
    "display_name",
    "given_name",
    "surname",
    "middle_name",
    "complete_name",
    "nickname",
    "initials",
    "generation",
    "company_name",
    "department",
    "job_title",
    "profession",
    "manager",
    "assistant_name",
    "office",
    "email_addresses",
    "phone_numbers",
    "physical_addresses",
    "im_addresses",
    "business_homepage",
    "birthday",
    "spouse_name",
    "children",
    "body",
    "categories",
    "last_modified_time",
)
CALENDAR_FIELDS = (
    "id",
    "changekey",
    "type",
    "subject",
    "location",
    "body",
    "categories",
    "sensitivity",
    "legacy_free_busy_status",
    "reminder_is_set",
    "reminder_minutes_before_start",
    "is_all_day",
    "is_cancelled",
    "uid",
    "organizer",
    "required_attendees",
    "optional_attendees",
    "resources",
    "recurrence",
    "start",
    "end",
    "ews_appointment_start_whole",
    "ews_appointment_end_whole",
    "_start_timezone",
    "_end_timezone",
    "modified_occurrences",
    "deleted_occurrences",
    "datetime_created",
    "last_modified_time",
)
EXCEPTION_FIELDS = (
    "id",
    "changekey",
    "type",
    "subject",
    "location",
    "body",
    "categories",
    "sensitivity",
    "legacy_free_busy_status",
    "reminder_is_set",
    "reminder_minutes_before_start",
    "is_all_day",
    "is_cancelled",
    "uid",
    "organizer",
    "required_attendees",
    "optional_attendees",
    "resources",
    "start",
    "end",
    "ews_appointment_start_whole",
    "ews_appointment_end_whole",
    "_start_timezone",
    "_end_timezone",
    "original_start",
    "datetime_created",
    "last_modified_time",
)
READ_ONLY = "EWS contacts and calendars are read-only sources in Email Sync."
_FOLDER_CLASSES = {"contacts": "ipf.contact", "calendars": "ipf.appointment"}


def _id(value):
    if value is None:
        return ""
    return str(getattr(value, "id", value) or "")


def _folder_path(folder, folders_by_id, root_id):
    parts = []
    current = folder
    seen = set()
    while current is not None:
        folder_id = _id(getattr(current, "id", None))
        if not folder_id or folder_id in seen or folder_id == root_id:
            break
        seen.add(folder_id)
        name = str(getattr(current, "name", None) or "").replace("/", "_").strip()
        if name:
            parts.append(name)
        parent = getattr(current, "parent_folder_id", None)
        parent_id = _id(parent)
        if not parent_id or parent_id == root_id:
            break
        current = folders_by_id.get(parent_id)
    return " › ".join(reversed(parts))


def _attachment_id(attachment):
    attachment_id = getattr(attachment, "attachment_id", None)
    return _id(attachment_id)


def _is_inline(attachment):
    return str(getattr(attachment, "is_inline", False)).casefold() in ("true", "1")


def _attachment_warning(event, attachment, reason):
    logger.warning(
        "Skipping attachment %s for event %s (%s): %s.",
        getattr(attachment, "name", None) or "attachment",
        _id(getattr(event, "id", None)),
        getattr(event, "subject", None) or "Untitled event",
        reason,
    )


def _raise(error):
    raise error


def _fields_for_account(fields, account):
    if account.version.build >= EXCHANGE_2013:
        return fields + ("text_body",)
    return fields


class EwsDavSource:
    def __init__(
        self,
        endpoint,
        kind,
        graph_contact_photos=True,
        graph_event_attachments=True,
    ):
        if kind not in ("contacts", "calendars"):
            raise ValueError("kind must be contacts or calendars")
        self.endpoint = endpoint
        self.kind = kind
        self.graph_contact_photos = graph_contact_photos
        self.graph_event_attachments = graph_event_attachments
        self.account = None
        self._folders_by_id = {}
        self._attachments = {}

    def connect(self):
        if self.account is None:
            self.account = call_ews(make_ews_account, self.endpoint)
        return self

    def reconnect(self):
        account, self.account = self.account, None
        if account is not None:
            release_ews_account(account)
        self._folders_by_id.clear()
        self._attachments.clear()
        return self.connect()

    def close(self):
        account, self.account = self.account, None
        self._folders_by_id.clear()
        self._attachments.clear()
        if account is not None:
            release_ews_account(account)

    def _account(self):
        if self.account is None:
            self.connect()
        return self.account

    def scopes(self):
        account = self._account()
        root = call_ews(lambda: account.msg_folder_root)
        folders = call_ews(lambda: list(root.walk()))
        folders_by_id = {_id(folder.id): folder for folder in folders if _id(getattr(folder, "id", None))}
        root_id = _id(getattr(root, "id", None))
        wanted_class = _FOLDER_CLASSES[self.kind]
        entries = []
        self._folders_by_id = {}
        for folder in folders:
            folder_id = _id(getattr(folder, "id", None))
            folder_class = str(getattr(folder, "folder_class", None) or "").casefold()
            if not folder_id or not folder_class.startswith(wanted_class):
                continue
            name = _folder_path(folder, folders_by_id, root_id)
            if not name:
                continue
            self._folders_by_id[folder_id] = folder
            entries.append((name, {"id": folder_id, "displayname": name}))
        entries.sort(key=lambda pair: (pair[0].casefold(), pair[1]["id"]))
        return _unique_scopes(entries)

    def _folder(self, scope):
        folder_id = _id(scope.collection.get("id"))
        folder = self._folders_by_id.get(folder_id)
        if folder is None or getattr(folder, "account", self.account) is not self.account:
            self.scopes()
            folder = self._folders_by_id.get(folder_id)
        if folder is None:
            raise PermanentError(f"EWS collection {scope.name!r} no longer exists.")
        return folder

    def _listing(self, folder, scope):
        account = self._account()
        fields = _fields_for_account(
            CONTACT_FIELDS if self.kind == "contacts" else CALENDAR_FIELDS,
            account,
        )
        if self.kind == "contacts" and self.graph_contact_photos:
            fields += ("attachments",)
        if self.kind == "calendars" and self.graph_event_attachments:
            fields += ("attachments",)
        query = call_ews(lambda: folder.all().only(*fields))
        if hasattr(query, "page_size"):
            query.page_size = 500
        listed = call_ews(lambda: list(query))
        errors = [item for item in listed if isinstance(item, Exception)]
        if errors:
            logger.warning(
                "EWS collection %s had %s item listing error(s); first error: %s",
                scope.name,
                len(errors),
                errors[0],
            )
        return [item for item in listed if not isinstance(item, Exception)]

    def _contact_photo(self, contact):
        for attachment in getattr(contact, "attachments", None) or ():
            if not isinstance(attachment, FileAttachment) or not attachment.is_contact_photo:
                continue
            try:
                content = call_ews(lambda attachment=attachment: attachment.content)
            except ErrorItemNotFound:
                logger.warning(
                    "EWS contact photo for %s disappeared before it could be downloaded.",
                    _id(getattr(contact, "id", None)),
                )
                return None
            if not content:
                return None
            return content, attachment.content_type
        return None

    def _contact_item(self, contact):
        photo = self._contact_photo(contact) if self.graph_contact_photos else None
        mapped = ews_contact_to_graph(contact, photo=photo)
        photo = mapped.pop("photo", None)
        vcard = contact_to_vcard(mapped)
        if photo is not None:
            vcard = add_vcard_photo(vcard, *photo)
        decoded = list(_decode_objects(vcard, "contacts"))
        for item in decoded:
            item.ref = _id(getattr(contact, "id", None))
            item.etag = getattr(contact, "changekey", None)
        return decoded

    def _modified_occurrences(self, master):
        occurrences = list(getattr(master, "modified_occurrences", None) or ())
        identified = [
            (occurrence, (_id(getattr(occurrence, "id", None)), getattr(occurrence, "changekey", None)))
            for occurrence in occurrences
        ]
        if any(not identity[0] for _occurrence, identity in identified):
            raise PermanentError("EWS modified occurrence is missing its item ID.")
        if not identified:
            return []
        account = self._account()
        fetched = call_ews(
            lambda: list(
                account.fetch(
                    ids=[identity for _occurrence, identity in identified],
                    only_fields=_fields_for_account(EXCEPTION_FIELDS, account),
                )
            )
        )
        if len(fetched) != len(identified):
            raise PermanentError("EWS returned an incomplete modified occurrence list.")
        exceptions = []
        for (occurrence, _identity), exception in zip(identified, fetched, strict=True):
            if isinstance(exception, Exception):
                if isinstance(exception, ErrorItemNotFound):
                    continue
                call_ews(_raise, exception)
            exceptions.append((exception, getattr(occurrence, "original_start", None)))
        return exceptions

    def _event_attachments(self, event):
        event_id = _id(getattr(event, "id", None))
        attachments = []
        for attachment in getattr(event, "attachments", None) or ():
            if not isinstance(attachment, FileAttachment):
                continue
            name = str(getattr(attachment, "name", None) or "attachment")
            if _is_inline(attachment):
                _attachment_warning(event, attachment, "inline attachments are not copied")
                continue
            try:
                size = int(attachment.size)
            except (TypeError, ValueError):
                size = None
            if size is not None and size > MAX_ATTACHMENT_BYTES:
                _attachment_warning(
                    event,
                    attachment,
                    f"file exceeds the {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB limit",
                )
                continue
            attachment_id = _attachment_id(attachment)
            if not attachment_id:
                _attachment_warning(event, attachment, "missing attachment ID")
                continue
            self._attachments[(event_id, attachment_id)] = attachment
            attachments.append(
                {
                    "id": attachment_id,
                    "name": name,
                    "content_type": str(
                        getattr(attachment, "content_type", None) or "application/octet-stream"
                    ),
                    "size": size or 0,
                }
            )
        return sorted(attachments, key=lambda attachment: attachment["id"])

    def _calendar_item(self, event):
        exceptions = self._modified_occurrences(event)
        cancelled = [
            getattr(occurrence, "start", occurrence)
            for occurrence in getattr(event, "deleted_occurrences", None) or ()
        ]
        mapped = ews_event_to_graph(event, exceptions=exceptions, cancelled_dates=cancelled)
        attachments = self._event_attachments(event) if self.graph_event_attachments else []
        event_id = _id(getattr(event, "id", None))
        placeholders = [
            (
                attachment["name"],
                attachment["content_type"],
                attachment["size"],
                GRAPH_ATTACHMENT_PREFIX + quote(event_id, safe="") + "/" + quote(attachment["id"], safe=""),
            )
            for attachment in attachments
        ]
        data = event_to_ics(
            mapped,
            exceptions=mapped["exceptionOccurrences"],
            cancelled=mapped["cancelledOccurrences"],
            attachment_placeholders=placeholders,
        )
        decoded = list(_decode_objects(data, "calendars"))
        if len(decoded) != 1:
            raise PermanentError("EWS event conversion did not produce exactly one event.")
        item = decoded[0]
        item.ref = event_id
        item.etag = getattr(event, "changekey", None)
        return item

    def items(self, scope, strict=False):
        if self.account is None:
            raise RuntimeError("EWS DAV source is not connected")
        folder = self._folder(scope)
        listed = self._listing(folder, scope)
        if self.kind == "contacts":
            items = []
            skipped = 0
            for contact in listed:
                if isinstance(contact, DistributionList) or not isinstance(contact, Contact):
                    skipped += 1
                    continue
                items.extend(self._contact_item(contact))
            if skipped:
                logger.warning(
                    "Skipping %s non-contact item(s) from EWS collection %s.",
                    skipped,
                    scope.name,
                )
            return items
        items = []
        for event in listed:
            if str(getattr(event, "type", "")) not in ("Single", "RecurringMaster"):
                continue
            items.append(self._calendar_item(event))
        return items

    def _fetch_attachment(self, event_id, attachment_id, name):
        try:
            items = call_ews(lambda: list(self.account.fetch(ids=[event_id], only_fields=["attachments"])))
        except ErrorItemNotFound:
            items = []
        for item in items:
            if isinstance(item, Exception):
                if isinstance(item, ErrorItemNotFound):
                    continue
                call_ews(_raise, item)
            for attachment in getattr(item, "attachments", None) or ():
                if not isinstance(attachment, FileAttachment) or _attachment_id(attachment) != attachment_id:
                    continue
                parent = getattr(attachment, "parent_item", None) or item
                parent.account = self.account
                attachment.parent_item = parent
                return attachment
        logger.warning(
            "EWS event %s or attachment %s disappeared before it could be downloaded.",
            event_id,
            name,
        )
        return None

    def materialize(self, data):
        if self.kind != "calendars":
            return data
        placeholders = graph_attachment_placeholders(data)
        if not placeholders:
            return data
        if self.account is None:
            raise RuntimeError("EWS DAV source is not connected")
        replacements = {}
        for uri, name, content_type, _size in placeholders:
            encoded_ids = uri[len(GRAPH_ATTACHMENT_PREFIX) :]
            encoded_event_id, separator, encoded_attachment_id = encoded_ids.partition("/")
            if not separator:
                logger.warning("Skipping malformed EWS attachment placeholder %s.", uri)
                replacements[uri] = None
                continue
            event_id = unquote(encoded_event_id)
            attachment_id = unquote(encoded_attachment_id)
            attachment = self._attachments.get((event_id, attachment_id))
            if attachment is None:
                attachment = self._fetch_attachment(event_id, attachment_id, name)
                if attachment is None:
                    replacements[uri] = None
                    continue
            parent = getattr(attachment, "parent_item", None)
            if parent is not None:
                parent.account = self.account
            try:
                content = call_ews(lambda attachment=attachment: attachment.content)
            except ErrorItemNotFound:
                logger.warning("EWS attachment %s for event %s disappeared before download.", name, event_id)
                replacements[uri] = None
                continue
            finally:
                self._attachments.pop((event_id, attachment_id), None)
            if content is None:
                raise PermanentError(f"EWS attachment {name} for event {event_id} returned no content.")
            if len(content) > MAX_ATTACHMENT_BYTES:
                logger.warning(
                    "Skipping attachment %s for event %s: file exceeds the %s MiB limit.",
                    name,
                    event_id,
                    MAX_ATTACHMENT_BYTES // (1024 * 1024),
                )
                replacements[uri] = None
                continue
            replacements[uri] = (name, content_type, content)
        return replace_graph_attachment_placeholders(data, replacements)

    def put(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def update(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def delete(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def get(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)
