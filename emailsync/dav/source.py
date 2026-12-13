"""DAV and Takeout-file sources for contacts and calendars."""

import os
import zipfile
from dataclasses import dataclass
from pathlib import Path

from emailsync.connectors.dav import DavClient
from emailsync.dav.vobjects import (
    contact_fingerprint,
    content_hash,
    ensure_vcard_uid,
    event_fingerprint,
    split_ics,
    split_vcards,
    vcard_info,
)


@dataclass
class DavScope:
    name: str
    collection: dict


@dataclass
class DavItem:
    uid: str
    data: bytes
    fingerprint: str
    ref: str = ""
    etag: str | None = None
    ambiguous: bool = False


class DavSource:
    def __init__(self, endpoint, kind):
        self.endpoint = endpoint
        self.kind = kind
        self.client = None

    def connect(self):
        if self.endpoint.type == "file":
            return self
        self.client = DavClient(self.endpoint, "carddav" if self.kind == "contacts" else "caldav")
        self.client.discover()
        return self

    def reconnect(self):
        self.close()
        return self.connect()

    def close(self):
        if self.client:
            self.client.close()
            self.client = None

    def scopes(self):
        if self.endpoint.type == "file":
            return [
                DavScope(name=name, collection={"href": "", "displayname": name, "files": files})
                for name, files in _file_collections(self.endpoint.files, self.kind)
            ]
        _home, collections = self.client.discover()
        return [DavScope(name=item["displayname"], collection=item) for item in collections]

    def items(self, scope: DavScope, strict: bool = False):
        if self.endpoint.type == "file":
            items = []
            for _filename, data in scope.collection.get("files", []):
                items.extend(_decode_objects(data, self.kind))
            return items
        items = []
        for href, etag, data in self.client.list_objects(scope.collection, strict=strict):
            decoded = list(_decode_objects(data, self.kind))
            for item in decoded:
                item.ref = href
                item.etag = etag
                item.ambiguous = len(decoded) > 1
            items.extend(decoded)
        return items

    def put(self, collection, filename, data):
        if self.client is None:
            raise RuntimeError("DAV source is not connected")
        return self.client.put(collection, filename, data)

    def update(self, _collection, ref, etag, data):
        if self.client is None:
            raise RuntimeError("DAV source is not connected")
        return self.client.update(ref, data, etag)

    def delete(self, ref, etag):
        if self.client is None:
            raise RuntimeError("DAV source is not connected")
        return self.client.delete(ref, etag)

    def get(self, ref):
        if self.client is None:
            raise RuntimeError("DAV source is not connected")
        return self.client.get(ref)


MAX_TAKEOUT_ENTRY_BYTES = 200 * 1024 * 1024
MAX_TAKEOUT_TOTAL_BYTES = 500 * 1024 * 1024
MAX_TAKEOUT_ENTRIES = 10_000


class TakeoutLimitError(ValueError):
    pass


def _megabytes(size: int) -> str:
    return f"{size // (1024 * 1024)} MB"


class _ReadBudget:
    def __init__(self):
        self.total = 0
        self.entries = 0

    def reserve(self, label: str, size: int):
        if size > MAX_TAKEOUT_ENTRY_BYTES:
            raise TakeoutLimitError(
                f"{label} is larger than the {_megabytes(MAX_TAKEOUT_ENTRY_BYTES)} limit per file"
            )
        self.entries += 1
        if self.entries > MAX_TAKEOUT_ENTRIES:
            raise TakeoutLimitError(f"Takeout files contain more than {MAX_TAKEOUT_ENTRIES} files to import")
        self.total += size
        if self.total > MAX_TAKEOUT_TOTAL_BYTES:
            raise TakeoutLimitError(
                f"Takeout files expand to more than the {_megabytes(MAX_TAKEOUT_TOTAL_BYTES)} total limit"
            )


def _read_limited(handle, label: str, declared: int) -> bytes:
    data = handle.read(declared + 1)
    if len(data) > declared:
        raise TakeoutLimitError(f"{label} is larger than its recorded size")
    return data


def _file_collections(paths: list[str], kind: str):
    wanted = ".vcf" if kind == "contacts" else ".ics"
    budget = _ReadBudget()
    for path in paths:
        source = Path(path)
        if source.suffix.lower() == ".zip":
            with zipfile.ZipFile(source) as archive:
                grouped = {}
                for info in archive.infolist():
                    name = info.filename
                    if info.is_dir() or Path(name).suffix.lower() != wanted:
                        continue
                    label = f"{source.name}: {name}"
                    budget.reserve(label, info.file_size)
                    with archive.open(info) as handle:
                        data = _read_limited(handle, label, info.file_size)
                    grouped.setdefault(Path(name).stem, []).append((Path(name).name, data))
                yield from grouped.items()
        elif source.suffix.lower() == wanted:
            with source.open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                budget.reserve(source.name, size)
                data = _read_limited(handle, source.name, size)
            yield source.stem, [(source.name, data)]


def _decode_objects(data: str | bytes, kind: str):
    if isinstance(data, bytes):
        text = data.decode("utf-8", "replace")
    else:
        text = data
    if kind == "contacts":
        for card in split_vcards(text):
            uid, card = ensure_vcard_uid(card)
            _uid, fn, emails = vcard_info(card)
            yield DavItem(uid, card.encode("utf-8"), contact_fingerprint(fn, emails))
        return
    for uid, calendar in split_ics(text):
        from icalendar import Calendar

        parsed = Calendar.from_ical(calendar)
        components = [c for c in parsed.subcomponents if c.name in ("VEVENT", "VTODO", "VJOURNAL")]
        component = components[0] if components else None
        summary = str(component.get("summary", "")) if component else ""
        start = component.get("dtstart") if component else None
        yield DavItem(uid, calendar, event_fingerprint(summary, start))


def hash_for_uid(data: str | bytes, kind: str, uid: str) -> str | None:
    items = list(_decode_objects(data, kind))
    if len(items) != 1 or items[0].uid != uid:
        return None
    return content_hash(items[0].data)
