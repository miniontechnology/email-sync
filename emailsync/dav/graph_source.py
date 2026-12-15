"""Read-only Microsoft Graph contacts and calendar sources."""

from urllib.parse import quote

from emailsync.connectors.graph import GraphClient, GraphForbiddenError, GraphNotFoundError
from emailsync.dav.graph_convert import contact_to_vcard, event_to_ics
from emailsync.dav.source import DavScope, _decode_objects
from emailsync.errors import PermanentError

EVENT_FIELDS = (
    "id,iCalUId,subject,body,start,end,originalStartTimeZone,originalEndTimeZone,isAllDay,"
    "location,attendees,organizer,recurrence,type,seriesMasterId,isCancelled,showAs,sensitivity,"
    "categories,isReminderOn,reminderMinutesBeforeStart,createdDateTime,lastModifiedDateTime,"
    "originalStart,occurrenceId,onlineMeeting,changeKey"
)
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
    def __init__(self, endpoint, kind, transport=None):
        if kind not in ("contacts", "calendars"):
            raise ValueError("kind must be contacts or calendars")
        self.endpoint = endpoint
        self.kind = kind
        self.transport = transport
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

            def folder_sort_key(folder):
                return (
                    str(folder.get("displayName") or "").casefold(),
                    str(folder.get("id") or ""),
                )

            visited = set()

            def add_folder(folder, ancestors=(), depth=0):
                folder_id = str(folder.get("id") or "")
                if folder_id and folder_id in visited:
                    return
                if folder_id:
                    visited.add(folder_id)
                display_name = str(folder.get("displayName") or folder_id or "Contacts")
                name = " › ".join((*ancestors, display_name)) if ancestors else display_name
                entries.append(
                    (
                        name,
                        {
                            "href": f"{self.user_path}/contactFolders/{quote(folder_id, safe='')}/contacts",
                            "id": folder.get("id"),
                            "displayname": folder.get("displayName") or "",
                        },
                    )
                )
                if not folder_id or depth >= 10:
                    return
                try:
                    children = list(
                        self.client.iter_values(
                            f"{self.user_path}/contactFolders/{quote(folder_id, safe='')}/childFolders",
                            {"$top": 100},
                        )
                    )
                except GraphNotFoundError:
                    return
                children.sort(key=folder_sort_key)
                for child in children:
                    add_folder(child, (*ancestors, display_name), depth + 1)

            folders = list(self.client.iter_values(f"{self.user_path}/contactFolders", {"$top": 100}))
            folders.sort(key=folder_sort_key)
            for folder in folders:
                add_folder(folder)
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
                decoded = list(_decode_objects(contact_to_vcard(contact), "contacts"))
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
            data = event_to_ics(master, exceptions=exceptions, cancelled=cancelled)
            decoded = list(_decode_objects(data, "calendars"))
            if len(decoded) != 1:
                raise PermanentError("Microsoft Graph event conversion did not produce exactly one event.")
            item = decoded[0]
            item.ref = str(master.get("id") or "")
            item.etag = master.get("changeKey")
            items.append(item)
        return items

    def put(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def update(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def delete(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)

    def get(self, *_args, **_kwargs):
        raise PermanentError(READ_ONLY)
