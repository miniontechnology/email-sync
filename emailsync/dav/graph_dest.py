"""Microsoft Graph contacts and calendar destinations."""

import base64
import datetime as dt
import logging
import re
from urllib.parse import quote

from emailsync.connectors.graph import (
    GraphBadRequestError,
    GraphClient,
    GraphNotFoundError,
    GraphPreconditionFailedError,
)
from emailsync.dav.graph_attachments import fetch_event_attachments
from emailsync.dav.graph_convert import (
    UID_PROPERTY_ID,
    _fold_line,
    _parse_datetime,
    contact_to_vcard,
    event_to_ics,
    ics_to_graph_event,
    vcard_photo,
    vcard_to_graph_contact,
)
from emailsync.dav.graph_folders import contact_folder_entries
from emailsync.dav.graph_source import EVENT_FIELDS, EVENT_HEADERS, _unique_scopes
from emailsync.dav.source import _decode_objects
from emailsync.dav.vobjects import ensure_vcard_uid
from emailsync.errors import PermanentError

UID_EXPAND = f"singleValueExtendedProperties($filter=id eq '{UID_PROPERTY_ID}')"
PENDING_PROPERTY_ID = "String {6f0f4b7e-2f6b-4a8e-9d3c-5b1e7c2a9f41} Name EmailSyncPending"
EVENT_EXPAND = (
    f"singleValueExtendedProperties($filter=id eq '{UID_PROPERTY_ID}' or id eq '{PENDING_PROPERTY_ID}')"
)
MAX_CONTACT_PHOTO_BYTES = 4 * 1024 * 1024
SMALL_ATTACHMENT_BYTES = 3 * 1024 * 1024
MAX_DEST_ATTACHMENT_BYTES = 150 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
logger = logging.getLogger(__name__)


class GraphDestinationBase:
    expand = ""
    expand_label = "destination property"

    def __init__(self, endpoint, kind="contacts", transport=None):
        self.endpoint = endpoint
        self.kind = kind
        self.transport = transport
        self.client = None
        self.user_path = f"/users/{quote(endpoint.act_as, safe='@')}" if endpoint.act_as else "/me"
        self.home = None
        self.collections = []
        self.direct = False
        self._expand_warning_logged = False
        self._uid_expand_supported = True
        self._pending = {}
        self._event_types = {}

    def reconnect(self):
        self.close()
        return self.connect()

    def close(self):
        if self.client:
            self.client.close()
            self.client = None

    def _new_client(self):
        return GraphClient(self.endpoint, transport=self.transport)

    def _warn_expand_fallback(self):
        if self._expand_warning_logged:
            return
        self._expand_warning_logged = True
        logger.warning(
            "Microsoft Graph rejected the %s expansion; using Graph IDs and "
            "fingerprint matching for destination deduplication.",
            self.expand_label,
        )

    def _disable_uid_expansion(self):
        self._uid_expand_supported = False
        self._warn_expand_fallback()

    def _iter_expanded_values(self, path, params=None, headers=None):
        params = dict(params or {})
        request_headers = {"headers": headers} if headers is not None else {}
        if not self._uid_expand_supported:
            return list(self.client.iter_values(path, params, **request_headers))
        try:
            return list(
                self.client.iter_values(
                    path,
                    {**params, "$expand": self.expand},
                    **request_headers,
                )
            )
        except GraphBadRequestError:
            self._disable_uid_expansion()
            return list(self.client.iter_values(path, params, **request_headers))

    def _get_expanded(self, path, params=None, headers=None):
        params = dict(params or {})
        request_headers = {"headers": headers} if headers is not None else {}
        if not self._uid_expand_supported:
            return self.client.get(path, params=params, **request_headers)
        try:
            return self.client.get(
                path,
                params={**params, "$expand": self.expand},
                **request_headers,
            )
        except GraphBadRequestError:
            self._disable_uid_expansion()
            return self.client.get(path, params=params, **request_headers)

    def _extended_property(self, item, property_id):
        if not self._uid_expand_supported:
            return None
        for prop in item.get("singleValueExtendedProperties") or []:
            if str(prop.get("id") or "").casefold() == property_id.casefold():
                return prop.get("value")
        return None


class GraphContactsDestination(GraphDestinationBase):
    expand = UID_EXPAND
    expand_label = "contact UID"

    def __init__(self, endpoint, kind="contacts", transport=None):
        if kind != "contacts":
            raise ValueError("Graph contacts destination only supports contacts")
        super().__init__(endpoint, kind, transport)
        self.home = f"{self.user_path}/contacts"

    def connect(self):
        client = self._new_client()
        try:
            client.get(f"{self.user_path}/contactFolders", params={"$top": 1, "$select": "id"})
            entries = [
                (
                    "Contacts",
                    {
                        "href": f"{self.user_path}/contacts",
                        "id": None,
                        "folder_id": None,
                        "folder_name": "Contacts",
                        "parent_id": None,
                        "path_parts": (),
                        "displayname": "Contacts",
                    },
                ),
                *contact_folder_entries(client, self.user_path),
            ]
        except BaseException:
            client.close()
            raise
        self.client = client
        self.collections = [scope.collection for scope in _unique_scopes(entries)]
        return self

    def _list_contacts(self, collection):
        return self._iter_expanded_values(collection["href"], {"$top": 100})

    def _get_contact(self, ref):
        path = f"{self.user_path}/contacts/{quote(str(ref), safe='')}"
        return self._get_expanded(path)

    def _uid(self, contact):
        value = self._extended_property(contact, UID_PROPERTY_ID)
        if value is not None and str(value).strip():
            return str(value).strip()
        return str(contact.get("id") or "")

    def _contact_vcard(self, contact, uid):
        vcard = contact_to_vcard({**contact, "id": ""})
        uid_line = f"{_fold_line(f'UID:{uid}')}\r\n"
        vcard = vcard.replace("UID:\r\n", uid_line, 1)
        ref = str(contact.get("id") or "")
        if ref:
            photo = self.client.get_bytes(f"{self.user_path}/contacts/{quote(ref, safe='')}/photo/$value")
            if photo is not None:
                photo_bytes, content_type = photo
                media_type = str(content_type or "image/jpeg").split(";", 1)[0].strip().lower()
                if media_type.startswith("image/") or media_type == "application/octet-stream":
                    photo_type = (
                        media_type.split("/", 1)[-1].upper() if media_type.startswith("image/") else "JPEG"
                    )
                    photo_line = (
                        f"PHOTO;ENCODING=b;TYPE={photo_type}:{base64.b64encode(photo_bytes).decode('ascii')}"
                    )
                    vcard = vcard.replace(
                        "END:VCARD\r\n",
                        f"{_fold_line(photo_line)}\r\nEND:VCARD\r\n",
                    )
        return vcard

    def items(self, collection, strict=False):
        if self.client is None:
            raise RuntimeError("Microsoft Graph destination is not connected")
        items = []
        for contact in self._list_contacts(collection):
            ref = str(contact.get("id") or "")
            uid = self._uid(contact)
            if not ref or not uid:
                continue
            vcard = self._contact_vcard(contact, uid)
            for item in _decode_objects(vcard, "contacts"):
                item.uid = uid
                item.ref = ref
                item.etag = contact.get("@odata.etag")
                items.append(item)
        return items

    def create_collection(self, name):
        if self.client is None:
            raise RuntimeError("Microsoft Graph destination is not connected")
        name = str(name or "").strip()
        if name == "Contacts":
            return next(collection for collection in self.collections if collection["id"] is None)
        parts = [part.strip() for part in name.split(" › ")]
        if not parts or any(not part for part in parts):
            raise PermanentError("A Microsoft Graph contact folder name cannot be empty.")

        parent_id = None
        created = None
        path_parts = []
        for part in parts:
            path_parts.append(part)
            path_name = " › ".join(path_parts)
            path_key = tuple(value.casefold() for value in path_parts)
            existing = next(
                (
                    collection
                    for collection in self.collections
                    if collection.get("folder_id")
                    and tuple(str(value).casefold() for value in collection.get("path_parts") or ())
                    == path_key
                ),
                None,
            )
            if existing:
                parent_id = existing["folder_id"]
                created = existing
                continue

            if parent_id:
                parent_path = f"{self.user_path}/contactFolders/{quote(str(parent_id), safe='')}/childFolders"
            else:
                parent_path = f"{self.user_path}/contactFolders"
            response = self.client.post(parent_path, {"displayName": part})
            folder_id = str(response.get("id") or "")
            if not folder_id:
                raise PermanentError("Microsoft Graph did not return an ID for the new contact folder.")
            created = {
                "href": (f"{self.user_path}/contactFolders/{quote(folder_id, safe='')}/contacts"),
                "id": folder_id,
                "folder_id": folder_id,
                "folder_name": part,
                "parent_id": parent_id,
                "path_parts": tuple(path_parts),
                "displayname": path_name,
            }
            self.collections.append(created)
            parent_id = folder_id
        return created

    def put(self, collection, filename, data):
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
        uid, normalized = ensure_vcard_uid(text)
        body = vcard_to_graph_contact(normalized.encode("utf-8"))
        body["singleValueExtendedProperties"] = [{"id": UID_PROPERTY_ID, "value": uid}]
        response = self.client.post(collection["href"], body)
        ref = str(response.get("id") or "")
        if not ref:
            raise PermanentError("Microsoft Graph did not return an ID for the created contact.")
        self._upload_photo(ref, data)
        return ref

    def _upload_photo(self, ref, data):
        photo = vcard_photo(data)
        if photo is None:
            return
        photo_bytes, content_type = photo
        if len(photo_bytes) > MAX_CONTACT_PHOTO_BYTES:
            logger.warning("Skipping Graph contact photo over 4 MB for contact %s.", ref)
            return
        if content_type not in ("image/jpeg", "image/png", "image/gif"):
            content_type = "image/jpeg"
        path = f"{self.user_path}/contacts/{quote(str(ref), safe='')}/photo/$value"
        try:
            self.client.put_bytes(path, photo_bytes, content_type)
        except Exception as exc:
            logger.warning("Graph contact photo upload failed for contact %s: %s", ref, exc)

    def update(self, collection, ref, etag, data):
        path = f"{self.user_path}/contacts/{quote(str(ref), safe='')}"
        headers = {"If-Match": str(etag)} if etag else None
        body = vcard_to_graph_contact(data)
        try:
            self.client.patch(path, body, headers=headers)
        except (GraphNotFoundError, GraphPreconditionFailedError):
            return False
        self._upload_photo(ref, data)
        return True

    def delete(self, ref, etag):
        path = f"{self.user_path}/contacts/{quote(str(ref), safe='')}"
        try:
            self.client.delete(path)
        except GraphNotFoundError:
            return False
        return True

    def get(self, ref):
        contact = self._get_contact(ref)
        uid = self._uid(contact)
        vcard = self._contact_vcard(contact, uid)
        return contact.get("@odata.etag"), vcard.encode("utf-8")


class GraphCalendarsDestination(GraphDestinationBase):
    expand = EVENT_EXPAND
    expand_label = "calendar event UID and pending marker"
    event_headers = {"Prefer": f'{EVENT_HEADERS.get("Prefer", "")}, outlook.timezone="UTC"'.lstrip(", ")}
    instance_headers = {"Prefer": 'outlook.timezone="UTC"'}
    patch_fields = (
        "start",
        "end",
        "isAllDay",
        "subject",
        "body",
        "location",
        "showAs",
        "sensitivity",
        "isReminderOn",
        "reminderMinutesBeforeStart",
        "categories",
    )

    def __init__(self, endpoint, kind="calendars", transport=None):
        if kind != "calendars":
            raise ValueError("Graph calendar destination only supports calendars")
        super().__init__(endpoint, kind, transport)
        self.home = f"{self.user_path}/calendars"

    def connect(self):
        client = self._new_client()
        try:
            entries = []
            for calendar in client.iter_values(self.home, {"$top": 100}):
                calendar_id = str(calendar.get("id") or "")
                if not calendar_id:
                    continue
                name = str(calendar.get("name") or calendar_id)
                entries.append(
                    (
                        name,
                        {
                            "href": (f"{self.home}/{quote(calendar_id, safe='')}/events"),
                            "id": calendar_id,
                            "name": name,
                            "displayname": name,
                        },
                    )
                )
        except BaseException:
            client.close()
            raise
        self.client = client
        self.collections = [scope.collection for scope in _unique_scopes(entries)]
        return self

    def create_collection(self, name):
        if self.client is None:
            raise RuntimeError("Microsoft Graph destination is not connected")
        name = str(name or "").strip()
        if not name:
            raise PermanentError("A Microsoft Graph calendar name cannot be empty.")
        existing = next(
            (
                collection
                for collection in self.collections
                if str(collection.get("displayname") or collection.get("name") or "").casefold()
                == name.casefold()
            ),
            None,
        )
        if existing:
            return existing
        response = self.client.post(self.home, {"name": name})
        calendar_id = str(response.get("id") or "")
        if not calendar_id:
            raise PermanentError("Microsoft Graph did not return an ID for the new calendar.")
        created = {
            "href": f"{self.home}/{quote(calendar_id, safe='')}/events",
            "id": calendar_id,
            "name": str(response.get("name") or name),
            "displayname": str(response.get("name") or name),
        }
        self.collections.append(created)
        return created

    def _event_uid(self, event):
        value = self._extended_property(event, UID_PROPERTY_ID)
        return str(value) if value is not None else str(event.get("id") or "")

    @staticmethod
    def _raw_extended_property(event, property_id):
        for prop in event.get("singleValueExtendedProperties") or []:
            if str(prop.get("id") or "").casefold() == property_id.casefold():
                return prop.get("value")
        return None

    def _pending_value(self, event):
        value = self._extended_property(event, PENDING_PROPERTY_ID)
        return str(value) if value is not None else None

    def _pending_event_details(self, ref):
        try:
            return self.client.get(
                self._event_path(ref),
                params={"$select": "id,type", "$expand": EVENT_EXPAND},
                headers=self.event_headers,
            )
        except GraphNotFoundError:
            return None
        except GraphBadRequestError as exc:
            raise PermanentError(
                "Microsoft Graph rejected the pending-marker lookup needed to safely resume a calendar event."
            ) from exc

    def _event_items(self, collection):
        return self._iter_expanded_values(
            collection["href"],
            {"$top": 100, "$select": EVENT_FIELDS},
            self.event_headers,
        )

    def items(self, collection, strict=False):
        if self.client is None:
            raise RuntimeError("Microsoft Graph destination is not connected")
        events_by_uid = {}
        records = []
        for event in self._event_items(collection):
            ref = str(event.get("id") or "")
            if not ref:
                continue
            pending_event = event
            if not self._uid_expand_supported and event.get("type") in ("seriesMaster", "singleInstance"):
                pending_event = self._pending_event_details(ref)
                if pending_event is None:
                    continue
            if self._uid_expand_supported:
                uid = self._event_uid(event)
                pending_value = self._pending_value(event)
                stored_uid = self._raw_extended_property(event, UID_PROPERTY_ID)
            else:
                stored_uid = self._raw_extended_property(pending_event, UID_PROPERTY_ID)
                uid = (
                    str(stored_uid)
                    if stored_uid is not None and str(stored_uid)
                    else str(event.get("id") or "")
                )
                pending_value = self._raw_extended_property(pending_event, PENDING_PROPERTY_ID)
                pending_value = str(pending_value) if pending_value is not None else None
            if pending_value in ("1", "2") and (stored_uid is None or not str(stored_uid)):
                raise PermanentError(
                    "Microsoft Graph marked a calendar event as pending without its sync UID."
                )
            if not uid:
                continue
            record = (event, uid, ref, pending_value)
            records.append(record)
            events_by_uid.setdefault(uid, []).append(record)

        visible_refs = set()
        for uid, uid_events in events_by_uid.items():
            visible = [record for record in uid_events if record[3] not in ("1", "2")]
            replacing = [record for record in uid_events if record[3] == "2"]
            incomplete = [record for record in uid_events if record[3] == "1"]
            pending_refs = [record[2] for record in incomplete]
            if visible:
                visible_refs.update(record[2] for record in visible)
                pending_refs.extend(record[2] for record in replacing)
            elif replacing:
                visible_refs.add(replacing[0][2])
                pending_refs.extend(record[2] for record in replacing[1:])
            if pending_refs:
                tracked = self._pending.setdefault(uid, [])
                tracked.extend(ref for ref in pending_refs if ref not in tracked)

        items = []
        for event, uid, ref, _pending_value in records:
            if ref not in visible_refs:
                continue
            self._event_types[ref] = str(event.get("type") or "")
            attachments = fetch_event_attachments(
                self.client,
                self.user_path,
                event,
                MAX_DEST_ATTACHMENT_BYTES,
            )
            ics = event_to_ics({**event, "iCalUId": uid}, attachments=attachments)
            for item in _decode_objects(ics, "calendars"):
                item.uid = uid
                item.ref = ref
                item.etag = event.get("@odata.etag")
                items.append(item)
        return items

    def _event_path(self, ref):
        return f"{self.user_path}/events/{quote(str(ref), safe='')}"

    def _event_exists(self, ref):
        try:
            self.client.get(self._event_path(ref), params={"$select": "id"})
        except GraphNotFoundError:
            return False
        except Exception:
            return None
        return True

    def _graph_datetime(self, value):
        if isinstance(value, dict):
            return _parse_datetime(value)
        text = str(value or "").strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return dt.date.fromisoformat(text)
        return _parse_datetime({"dateTime": text, "timeZone": "UTC"})

    def _instance_matches(self, original_start, recurrence_id, all_day):
        try:
            graph_start = self._graph_datetime(original_start)
        except (TypeError, ValueError):
            return False
        if all_day:
            if isinstance(graph_start, dt.datetime):
                graph_start = graph_start.date()
            return graph_start == recurrence_id
        if not isinstance(graph_start, dt.datetime):
            return False
        graph_start = graph_start.astimezone(dt.UTC).replace(second=0, microsecond=0)
        recurrence_id = recurrence_id.astimezone(dt.UTC).replace(second=0, microsecond=0)
        return graph_start == recurrence_id

    def _find_instance(self, series_id, recurrence_id, all_day):
        if isinstance(recurrence_id, dt.date) and not isinstance(recurrence_id, dt.datetime):
            window_start = dt.datetime.combine(recurrence_id - dt.timedelta(days=1), dt.time.min, dt.UTC)
            window_end = dt.datetime.combine(recurrence_id + dt.timedelta(days=1), dt.time.min, dt.UTC)
        else:
            window_start = recurrence_id.astimezone(dt.UTC) - dt.timedelta(days=1)
            window_end = recurrence_id.astimezone(dt.UTC) + dt.timedelta(days=1)
        path = f"{self._event_path(series_id)}/instances"
        params = {
            "$select": "id,originalStart,start",
            "startDateTime": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for instance in self.client.iter_values(path, params, headers=self.instance_headers):
            if self._instance_matches(instance.get("originalStart"), recurrence_id, all_day):
                return instance
        return None

    def _put_uid(self, data):
        items = list(_decode_objects(data, "calendars"))
        if not items:
            raise PermanentError("Microsoft Graph calendar items need a UID.")
        return items[0].uid

    def _clear_pending_for_uid(self, uid):
        pending = list(self._pending.get(uid, []))
        for ref in pending:
            try:
                self.client.delete(self._event_path(ref))
            except GraphNotFoundError:
                pass
        self._pending.pop(uid, None)

    def _upload_attachments(self, event_ref, event, attachments):
        for name, content_type, content in attachments:
            size = len(content)
            if size > MAX_DEST_ATTACHMENT_BYTES:
                logger.warning(
                    "Skipping attachment %s for event %s (%s): file exceeds 150 MB.",
                    name,
                    event.get("subject") or "Untitled event",
                    event_ref,
                )
                continue
            attachment_path = f"{self._event_path(event_ref)}/attachments"
            if size < SMALL_ATTACHMENT_BYTES:
                self.client.post(
                    attachment_path,
                    {
                        "@odata.type": "#microsoft.graph.fileAttachment",
                        "name": name,
                        "contentType": content_type or "application/octet-stream",
                        "contentBytes": base64.b64encode(content).decode("ascii"),
                    },
                )
                continue

            session = self.client.post(
                f"{attachment_path}/createUploadSession",
                {
                    "AttachmentItem": {
                        "attachmentType": "file",
                        "name": name,
                        "size": size,
                        "contentType": content_type or "application/octet-stream",
                    }
                },
            )
            upload_url = session.get("uploadUrl")
            if not upload_url:
                raise PermanentError("Microsoft Graph did not return an attachment upload URL.")
            for start in range(0, size, UPLOAD_CHUNK_BYTES):
                chunk = content[start : start + UPLOAD_CHUNK_BYTES]
                self.client.upload_session_put(upload_url, chunk, start, size)

    def _apply_series_exceptions(self, series_id, uid, body, overrides, exdates):
        all_day = bool(body.get("isAllDay"))
        for recurrence_id in exdates:
            instance = self._find_instance(series_id, recurrence_id, all_day)
            if instance is None:
                logger.warning(
                    "Microsoft Graph did not find an occurrence to delete for UID %s on %s.",
                    uid,
                    recurrence_id,
                )
                continue
            self.client.delete(self._event_path(instance["id"]))
        for recurrence_id, override in overrides:
            instance = self._find_instance(series_id, recurrence_id, all_day)
            if instance is None:
                logger.warning(
                    "Microsoft Graph did not find an occurrence to override for UID %s on %s.",
                    uid,
                    recurrence_id,
                )
                continue
            patch = {key: override[key] for key in self.patch_fields}
            self.client.patch(self._event_path(instance["id"]), patch)

    def _create(self, collection, data, final_pending):
        body, overrides, exdates, attachments = ics_to_graph_event(data)
        uid = self._put_uid(data)
        self._clear_pending_for_uid(uid)
        recurring = "recurrence" in body
        if not recurring and final_pending == "0" and not attachments:
            body["singleValueExtendedProperties"] = [{"id": UID_PROPERTY_ID, "value": uid}]
            response = self.client.post(collection["href"], body)
            ref = str(response.get("id") or "")
            if not ref:
                raise PermanentError("Microsoft Graph did not return an ID for the created event.")
            self._event_types[ref] = "singleInstance"
            return ref

        body["singleValueExtendedProperties"] = [
            {"id": UID_PROPERTY_ID, "value": uid},
            {"id": PENDING_PROPERTY_ID, "value": "1"},
        ]
        response = self.client.post(collection["href"], body)
        created_ref = str(response.get("id") or "")
        if not created_ref:
            raise PermanentError("Microsoft Graph did not return an ID for the created calendar event.")
        try:
            if recurring:
                self._apply_series_exceptions(created_ref, uid, body, overrides, exdates)
            self._upload_attachments(created_ref, body, attachments)
            self.client.patch(
                self._event_path(created_ref),
                {"singleValueExtendedProperties": [{"id": PENDING_PROPERTY_ID, "value": final_pending}]},
            )
        except BaseException:
            try:
                self.client.delete(self._event_path(created_ref))
            except BaseException:
                pass
            raise
        self._event_types[created_ref] = "seriesMaster" if recurring else "singleInstance"
        return created_ref

    def put(self, collection, filename, data):
        return self._create(collection, data, final_pending="0")

    def update(self, collection, ref, etag, data):
        body, overrides, exdates, attachments = ics_to_graph_event(data)
        if "recurrence" not in body and not overrides and not exdates and not attachments:
            if self._event_types.get(str(ref)) == "singleInstance":
                headers = {"If-Match": str(etag)} if etag else None
                try:
                    self.client.patch(self._event_path(ref), body, headers=headers)
                except (GraphNotFoundError, GraphPreconditionFailedError):
                    return False
                return True

        uid = self._put_uid(data)
        new_ref = self._create(collection, data, final_pending="2")
        try:
            try:
                self.client.delete(self._event_path(ref))
            except GraphNotFoundError:
                pass
            self.client.patch(
                self._event_path(new_ref),
                {"singleValueExtendedProperties": [{"id": PENDING_PROPERTY_ID, "value": "0"}]},
            )
            return True
        except Exception:
            old_state = self._event_exists(ref)
            if old_state is True:
                self._pending.setdefault(uid, []).append(new_ref)
                raise
            if old_state is False:
                try:
                    self.client.patch(
                        self._event_path(new_ref),
                        {"singleValueExtendedProperties": [{"id": PENDING_PROPERTY_ID, "value": "0"}]},
                    )
                except Exception:
                    pass
                return True
            raise

    def delete(self, ref, etag):
        try:
            self.client.delete(self._event_path(ref))
        except GraphNotFoundError:
            return False
        return True

    def get(self, ref):
        params = {"$select": EVENT_FIELDS}
        try:
            event = self.client.get(
                self._event_path(ref),
                params={**params, "$expand": self.expand},
                headers=self.event_headers,
            )
        except GraphBadRequestError as exc:
            raise PermanentError(
                "Microsoft Graph rejected the UID lookup needed to read back a calendar event."
            ) from exc
        uid = self._raw_extended_property(event, UID_PROPERTY_ID)
        if uid is None or not str(uid):
            raise PermanentError("Microsoft Graph did not return the stored UID for the calendar event.")
        event = {**event, "iCalUId": uid}
        attachments = fetch_event_attachments(
            self.client,
            self.user_path,
            event,
            MAX_DEST_ATTACHMENT_BYTES,
        )
        return event.get("@odata.etag"), event_to_ics(event, attachments=attachments)
