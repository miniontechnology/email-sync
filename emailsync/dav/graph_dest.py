"""Microsoft Graph contacts destination."""

import logging
from urllib.parse import quote

from emailsync.connectors.graph import (
    GraphBadRequestError,
    GraphClient,
    GraphNotFoundError,
    GraphPreconditionFailedError,
)
from emailsync.dav.graph_convert import (
    UID_PROPERTY_ID,
    _fold_line,
    contact_to_vcard,
    vcard_to_graph_contact,
)
from emailsync.dav.graph_folders import contact_folder_entries
from emailsync.dav.graph_source import _unique_scopes
from emailsync.dav.source import _decode_objects
from emailsync.dav.vobjects import ensure_vcard_uid
from emailsync.errors import PermanentError

UID_EXPAND = f"singleValueExtendedProperties($filter=id eq '{UID_PROPERTY_ID}')"
logger = logging.getLogger(__name__)


class GraphContactsDestination:
    def __init__(self, endpoint, kind="contacts", transport=None):
        if kind != "contacts":
            raise ValueError("Graph destination currently supports contacts only")
        self.endpoint = endpoint
        self.kind = kind
        self.transport = transport
        self.client = None
        self.user_path = f"/users/{quote(endpoint.act_as, safe='@')}" if endpoint.act_as else "/me"
        self.home = f"{self.user_path}/contacts"
        self.collections = []
        self.direct = False
        self._expand_warning_logged = False
        self._uid_expand_supported = True

    def connect(self):
        client = GraphClient(self.endpoint, transport=self.transport)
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

    def reconnect(self):
        self.close()
        return self.connect()

    def close(self):
        if self.client:
            self.client.close()
            self.client = None

    def _warn_expand_fallback(self):
        if self._expand_warning_logged:
            return
        self._expand_warning_logged = True
        logger.warning(
            "Microsoft Graph rejected the contact UID expansion; using Graph IDs and "
            "fingerprint matching for destination deduplication."
        )

    def _disable_uid_expansion(self):
        self._uid_expand_supported = False
        self._warn_expand_fallback()

    def _list_contacts(self, collection):
        if not self._uid_expand_supported:
            return list(self.client.iter_values(collection["href"], {"$top": 100}))
        try:
            return list(
                self.client.iter_values(
                    collection["href"],
                    {"$top": 100, "$expand": UID_EXPAND},
                )
            )
        except GraphBadRequestError:
            self._disable_uid_expansion()
            return list(self.client.iter_values(collection["href"], {"$top": 100}))

    def _get_contact(self, ref):
        path = f"{self.user_path}/contacts/{quote(str(ref), safe='')}"
        if not self._uid_expand_supported:
            return self.client.get(path)
        try:
            return self.client.get(path, params={"$expand": UID_EXPAND})
        except GraphBadRequestError:
            self._disable_uid_expansion()
            return self.client.get(path)

    def _uid(self, contact):
        if self._uid_expand_supported:
            for prop in contact.get("singleValueExtendedProperties") or []:
                if str(prop.get("id") or "").casefold() == UID_PROPERTY_ID.casefold():
                    value = str(prop.get("value") or "").strip()
                    if value:
                        return value
        return str(contact.get("id") or "")

    def _contact_vcard(self, contact, uid):
        vcard = contact_to_vcard({**contact, "id": ""})
        uid_line = f"{_fold_line(f'UID:{uid}')}\r\n"
        return vcard.replace("UID:\r\n", uid_line, 1)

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
        return ref

    def update(self, collection, ref, etag, data):
        path = f"{self.user_path}/contacts/{quote(str(ref), safe='')}"
        headers = {"If-Match": str(etag)} if etag else None
        body = vcard_to_graph_contact(data)
        try:
            self.client.patch(path, body, headers=headers)
        except (GraphNotFoundError, GraphPreconditionFailedError):
            return False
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
