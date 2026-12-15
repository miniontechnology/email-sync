"""Read-only Microsoft Graph contacts and calendar sources."""

import logging
from base64 import b64encode
from urllib.parse import quote, unquote

from emailsync.connectors.graph import GraphClient, GraphForbiddenError, GraphNotFoundError
from emailsync.dav.graph_attachments import (
    download_event_attachment,
    list_event_attachment_metadata,
)
from emailsync.dav.graph_convert import (
    GRAPH_ATTACHMENT_PREFIX,
    _fold_line,
    contact_to_vcard,
    event_to_ics,
    graph_attachment_placeholders,
    replace_graph_attachment_placeholders,
)
from emailsync.dav.graph_folders import contact_folder_entries
from emailsync.dav.source import DavScope, _decode_objects
from emailsync.errors import PermanentError

logger = logging.getLogger(__name__)

EVENT_FIELDS = (
    "id,iCalUId,subject,body,start,end,originalStartTimeZone,originalEndTimeZone,isAllDay,"
    "location,attendees,organizer,recurrence,type,seriesMasterId,isCancelled,showAs,sensitivity,"
    "categories,hasAttachments,isReminderOn,reminderMinutesBeforeStart,createdDateTime,"
    "lastModifiedDateTime,originalStart,occurrenceId,onlineMeeting,changeKey"
)
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
EVENT_HEADERS = {"Prefer": 'outlook.body-content-type="text"'}
READ_ONLY = "Microsoft 365 / Outlook contacts and calendars are read-only in Email Sync."


def _unique_scopes(entries):
    counts = {}
    scopes = []
    for name, collection in entries:
        name = str(name or "").strip() or "Unnamed"
        key = name.casefold()
        counts[key] = counts.get(key, 0) + 1
        unique_name = name if counts[key] == 1 else f"{name} ({counts[key]})"
        collection = {**collection, "displayname": unique_name}
        scopes.append(DavScope(unique_name, collection))
    return scopes


class GraphSource:
    def __init__(
        self, endpoint, kind, transport=None, graph_contact_photos=True, graph_event_attachments=True
    ):
        if kind not in ("contacts", "calendars"):
            raise ValueError("kind must be contacts or calendars")
        self.endpoint = endpoint
        self.kind = kind
        self.transport = transport
        self.graph_contact_photos = graph_contact_photos
        self.graph_event_attachments = graph_event_attachments
        self.client = None
        self.user_path = f"/users/{quote(endpoint.act_as, safe='@')}" if endpoint.act_as else "/me"

    def connect(self):
        client = GraphClient(self.endpoint, transport=self.transport)
        try:
            path = (
                f"{self.user_path}/contactFolders"
                if self.kind == "contacts"
                else f"{self.user_path}/calendars"
            )
            client.get(path, params={"$top": 1, "$select": "id"})
        except GraphForbiddenError as exc:
            client.close()
            if self.endpoint.act_as and not self.endpoint.microsoft_app_only:
                raise PermanentError(
                    f"Microsoft Graph refused access to '{self.endpoint.act_as}'. Your account "
                    "needs Full Access to that mailbox (or the folders must be shared with you); "
                    "if you added the mailbox after signing in, sign in again to grant shared "
                    "access."
                ) from exc
            raise
        except GraphNotFoundError as exc:
            client.close()
            if self.endpoint.act_as:
                raise PermanentError(
                    f"Microsoft Graph found no user '{self.endpoint.act_as}'. For contacts and "
                    "calendars, Act as mailbox must be the user's sign-in name (UPN) or object "
                    "ID, which can differ from their email address."
                ) from exc
            raise
        except BaseException:
            client.close()
            raise
        self.client = client
        return self

    def reconnect(self):
        self.close()
        return self.connect()

    def close(self):
        if self.client:
            self.client.close()
            self.client = None

    def scopes(self):
        if self.client is None:
            raise RuntimeError("Microsoft Graph source is not connected")
        if self.kind == "contacts":
            entries = [
                (
                    "Contacts",
                    {"href": f"{self.user_path}/contacts", "displayname": "Contacts"},
                )
            ]
            entries.extend(contact_folder_entries(self.client, self.user_path))
            return _unique_scopes(entries)

        calendars = list(self.client.iter_values(f"{self.user_path}/calendars", {"$top": 100}))
        calendars.sort(
            key=lambda item: (
                str(item.get("name") or "").casefold(),
                str(item.get("id") or ""),
            )
        )
        return _unique_scopes(
            (
                calendar.get("name") or calendar.get("id") or "Calendar",
                {
                    "href": (
                        f"{self.user_path}/calendars/{quote(str(calendar.get('id') or ''), safe='')}/events"
                    ),
                    "id": calendar.get("id"),
                    "displayname": calendar.get("name") or "",
                },
            )
            for calendar in calendars
        )

    def items(self, scope: DavScope, strict=False):
        if self.client is None:
            raise RuntimeError("Microsoft Graph source is not connected")
        if self.kind == "contacts":
            items = []
            for contact in self.client.iter_values(scope.collection["href"], {"$top": 100}):
                vcard = contact_to_vcard(contact)
                if self.graph_contact_photos and contact.get("id"):
                    photo = self.client.get_bytes(
                        f"{self.user_path}/contacts/{quote(str(contact['id']), safe='')}/photo/$value"
                    )
                    if photo is not None:
                        photo_bytes, content_type = photo
                        media_type = str(content_type or "image/jpeg").split(";", 1)[0].strip().lower()
                        if (
                            not media_type
                            or media_type.startswith("image/")
                            or media_type == "application/octet-stream"
                        ):
                            photo_type = (
                                media_type.split("/", 1)[-1].upper()
                                if media_type.startswith("image/")
                                else "JPEG"
                            )
                            photo_line = (
                                f"PHOTO;ENCODING=b;TYPE={photo_type}:{b64encode(photo_bytes).decode('ascii')}"
                            )
                            vcard = vcard.replace(
                                "END:VCARD\r\n",
                                f"{_fold_line(photo_line)}\r\nEND:VCARD\r\n",
                            )
                decoded = list(_decode_objects(vcard, "contacts"))
                for item in decoded:
                    item.ref = str(contact.get("id") or "")
                    item.etag = contact.get("changeKey")
                items.extend(decoded)
            return items

        items = []
        params = {"$top": 100, "$select": EVENT_FIELDS}
        for event in self.client.iter_values(scope.collection["href"], params=params, headers=EVENT_HEADERS):
            event_type = event.get("type")
            if event_type not in ("singleInstance", "seriesMaster"):
                continue
            exceptions = ()
            cancelled = ()
            master = event
            if event_type == "seriesMaster":
                event_id = quote(str(event.get("id") or ""), safe="")
                detail = self.client.get(
                    f"{self.user_path}/events/{event_id}",
                    params={
                        "$select": (f"{EVENT_FIELDS},exceptionOccurrences,cancelledOccurrences"),
                        "$expand": "exceptionOccurrences",
                    },
                    headers=EVENT_HEADERS,
                )
                master = detail
                exceptions = detail.get("exceptionOccurrences") or ()
                cancelled = detail.get("cancelledOccurrences") or ()
            attachment_placeholders = []
            if self.graph_event_attachments:
                attachments = list_event_attachment_metadata(
                    self.client,
                    self.user_path,
                    master,
                    MAX_ATTACHMENT_BYTES,
                )
                event_id = str(master.get("id") or "")
                attachment_placeholders = [
                    (
                        attachment["name"],
                        attachment["content_type"],
                        attachment["size"],
                        GRAPH_ATTACHMENT_PREFIX
                        + quote(event_id, safe="")
                        + "/"
                        + quote(attachment["id"], safe=""),
                    )
                    for attachment in attachments
                ]
            data = event_to_ics(
                master,
                exceptions=exceptions,
                cancelled=cancelled,
                attachment_placeholders=attachment_placeholders,
            )
            decoded = list(_decode_objects(data, "calendars"))
            if len(decoded) != 1:
                raise PermanentError("Microsoft Graph event conversion did not produce exactly one event.")
            item = decoded[0]
            item.ref = str(master.get("id") or "")
            item.etag = master.get("changeKey")
            items.append(item)
        return items

    def materialize(self, data: bytes) -> bytes:
        if self.kind != "calendars":
            return data
        placeholders = graph_attachment_placeholders(data)
        if not placeholders:
            return data
        if self.client is None:
            raise RuntimeError("Microsoft Graph source is not connected")

        replacements = {}
        for uri, name, content_type, size in placeholders:
            encoded_ids = uri[len(GRAPH_ATTACHMENT_PREFIX) :]
            encoded_event_id, separator, encoded_attachment_id = encoded_ids.partition("/")
            if not separator:
                logger.warning("Skipping malformed Graph attachment placeholder %s.", uri)
                replacements[uri] = None
                continue
            event_id = unquote(encoded_event_id)
            metadata = {
                "id": unquote(encoded_attachment_id),
                "name": name,
                "content_type": content_type,
                "size": size,
            }
            replacements[uri] = download_event_attachment(
                self.client,
                self.user_path,
                {"id": event_id},
                metadata,
                MAX_ATTACHMENT_BYTES,
            )
        return replace_graph_attachment_placeholders(data, replacements)

    def put(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def update(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def delete(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def get(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)
