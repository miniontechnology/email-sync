from dataclasses import dataclass, field

import pytest

from emailsync import db
from emailsync.dav.ews_dest import EwsContactsDestination
from emailsync.dav.jmap_dest import JmapDavDestination
from emailsync.dav.pipeline import DavDestination, DavMigration
from emailsync.dav.source import DavItem, DavScope, DavSource
from emailsync.dav.vobjects import vcard4_to_vcard3
from emailsync.errors import CollectionCreateRefused, ThrottledError, TransientError
from emailsync.jobs.control import RunControl
from emailsync.jobs.retry import MAX_ATTEMPTS
from emailsync.options import Endpoint, JobConfig, Options


@dataclass
class State:
    items_by_scope: dict
    destination: dict
    fail_after_put: bool = False
    put_calls: int = 0
    update_calls: list = field(default_factory=list)
    update_results: list = field(default_factory=list)
    create_calls: int = 0
    item_requests: list = field(default_factory=list)
    collections: list | None = None
    direct: bool = False
    home: str = "home"
    put_errors: list = field(default_factory=list)
    create_errors: list = field(default_factory=list)


class Source:
    def __init__(self, state, _endpoint, _kind):
        self.state = state

    def connect(self):
        return self

    def reconnect(self):
        return self

    def close(self):
        pass

    def scopes(self):
        return [DavScope(name, {"href": name, "displayname": name}) for name in self.state.items_by_scope]

    def items(self, scope, strict=False):
        return self.state.items_by_scope[scope.name]

    def delete(self, ref, etag):
        for items in self.state.items_by_scope.values():
            item = next((item for item in items if item.ref == ref), None)
            if item:
                if etag and item.etag != etag:
                    return False
                items.remove(item)
                return True
        return True


class Destination:
    def __init__(self, state, _endpoint, _kind):
        self.state = state
        self.collections = (
            state.collections
            if state.collections is not None
            else [{"href": "default", "displayname": "Default"}]
        )
        self.direct = state.direct
        self.home = state.home

    def connect(self):
        return self

    def reconnect(self):
        return self

    def close(self):
        pass

    def items(self, collection, strict=False):
        self.state.item_requests.append(collection["href"])
        return list(self.state.destination.get(collection["href"], []))

    def create_collection(self, name):
        self.state.create_calls += 1
        if self.state.create_errors:
            raise self.state.create_errors.pop(0)
        collection = {"href": name.lower(), "displayname": name}
        self.collections.append(collection)
        return collection

    def put(self, collection, filename, data):
        self.state.put_calls += 1
        if self.state.put_errors:
            raise self.state.put_errors.pop(0)
        destination = self.state.destination.setdefault(collection["href"], [])
        if any(item.data == data for item in destination):
            return False
        item = DavItem(
            filename.rsplit(".", 1)[0],
            data,
            "fingerprint:" + data.decode("utf-8", "replace"),
            ref=f"{collection['href']}/{filename}",
            etag='"etag-1"',
        )
        destination.append(item)
        if self.state.fail_after_put:
            self.state.fail_after_put = False
            from emailsync.errors import PermanentError

            raise PermanentError("simulated lost response after PUT")
        return item.ref

    def update(self, _collection, ref, etag, data):
        self.state.update_calls.append((ref, etag, data))
        result = self.state.update_results.pop(0) if self.state.update_results else True
        if isinstance(result, Exception):
            raise result
        if not result:
            return False
        item = next(item for items in self.state.destination.values() for item in items if item.ref == ref)
        item.data = data
        item.fingerprint = "fingerprint:" + data.decode("utf-8", "replace")
        item.etag = f'"etag-{len(self.state.update_calls) + 1}"'
        return True

    def get(self, ref):
        item = next(
            (item for items in self.state.destination.values() for item in items if item.ref == ref),
            None,
        )
        return (item.etag, item.data.decode()) if item else None

    def delete(self, ref, etag):
        for items in self.state.destination.values():
            item = next((item for item in items if item.ref == ref), None)
            if item:
                if item.etag != etag:
                    return False
                items.remove(item)
                return True
        return True


def config(kind="contacts", options=None):
    source_type, dest_type = ("carddav", "carddav") if kind == "contacts" else ("caldav", "caldav")
    return JobConfig(
        "DAV",
        {
            kind: {
                "source": Endpoint(source_type, url="https://source"),
                "dest": Endpoint(dest_type, url="https://dest"),
            },
            **(
                {
                    "calendars" if kind == "contacts" else "contacts": {"source": None, "dest": None},
                    "mail": {"source": None, "dest": None},
                }
            ),
        },
        options or Options(verify=False),
    )


def migrate(store, job_id, kind, state, options=None, log=None, control=None):
    return DavMigration(
        store,
        job_id,
        kind,
        config(kind, options),
        control or RunControl(),
        source_factory=lambda ep, k: Source(state, ep, k),
        dest_factory=lambda ep, k: Destination(state, ep, k),
        log=log,
    ).run()


class StopAfterThrottleControl(RunControl):
    def __init__(self):
        super().__init__()
        self.throttled = False

    def throttle(self, seconds, reason=None):
        self.throttled = True
        return super().throttle(seconds)

    def wait_throttle(self, on_wait=None):
        if self.throttled:
            self.stop("pause")
            return True
        return False


def test_dav_destination_items_carry_href_and_etag():
    href = "https://dav.example.test/addressbook/person.vcf"
    etag = '"etag-1"'
    data = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n"

    class Client:
        def list_objects(self, _collection, strict=False):
            return [(href, etag, data)]

    destination = DavDestination(Endpoint("carddav", url="https://dav.example.test"), "contacts")
    destination.client = Client()

    [item] = destination.items({"href": "https://dav.example.test/addressbook/"})

    assert item.uid == "person-1"
    assert item.ref == href
    assert item.etag == etag


@pytest.mark.parametrize("operation", ["put", "update"])
@pytest.mark.parametrize(
    ("versions", "convert"),
    [(("3.0",), True), (("3.0", "4.0"), False), (None, False)],
)
def test_dav_destination_converts_contacts_only_for_v3_collections(operation, versions, convert):
    data = b"BEGIN:VCARD\r\nVERSION:4.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n"
    collection = {"href": "addressbook"}
    if versions is not None:
        collection["vcard_versions"] = versions

    class Client:
        sent = None

        def put(self, _collection, _filename, content):
            self.sent = content
            return "created"

        def update(self, _ref, content, _etag):
            self.sent = content
            return True

    destination = DavDestination(Endpoint("carddav", url="https://dav.example.test"), "contacts")
    destination.client = Client()

    if operation == "put":
        destination.put(collection, "person-1.vcf", data)
    else:
        destination.update(collection, "person-1.vcf", '"etag"', data)

    expected = vcard4_to_vcard3(data) if convert else data
    assert destination.client.sent == expected
    if not convert:
        assert destination.client.sent is data


def test_two_way_migration_skips_vcard_conversion_for_v3_destination(tmp_path, monkeypatch):
    data = b"BEGIN:VCARD\r\nVERSION:4.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n"
    collection = {"href": "addressbook", "displayname": "Work", "vcard_versions": ("3.0",)}
    state = State(
        {"Work": [DavItem("person-1", data, "person-fingerprint")]},
        {},
        collections=[collection],
    )

    class Client:
        sent = None

        def list_objects(self, _collection, strict=False):
            return []

        def put(self, _collection, _filename, content):
            self.sent = content
            return "addressbook/person-1.vcf"

        def close(self):
            pass

    destination = DavDestination(Endpoint("carddav", url="https://dav.example.test"), "contacts")
    destination.collections = [collection]
    client = Client()
    destination.client = client
    destination.connect = lambda: destination
    job_store = db.Store(tmp_path / "two-way-vcard.db")
    job_id = job_store.create_job("Two-way contacts", {}, None)
    migration = DavMigration(
        job_store,
        job_id,
        "contacts",
        config("contacts", Options(two_way=True, sync_interval_minutes=15)),
        RunControl(),
        source_factory=lambda endpoint, kind: Source(state, endpoint, kind),
        dest_factory=lambda _endpoint, _kind: destination,
    )

    class Reconciler:
        def reconcile(self, **_kwargs):
            return False

    monkeypatch.setattr(migration, "_two_way_reconciler", lambda _source: Reconciler())
    result = migration.run()

    assert result.status == "completed"
    assert destination.convert_vcards is False
    assert client.sent is data


def test_dav_calendar_destination_suppresses_scheduling_for_put_and_update():
    class Client:
        def __init__(self):
            self.put_calls = []
            self.update_calls = []

        def put(self, collection, filename, data):
            self.put_calls.append((collection, filename, data))
            return "created"

        def update(self, ref, data, etag):
            self.update_calls.append((ref, data, etag))
            return True

        def get(self, _ref):
            return None

    client = Client()
    destination = DavDestination(Endpoint("caldav", url="https://dav.example.test"), "calendars")
    destination.client = client
    collection = {"href": "https://dav.example.test/calendar/"}
    data = b"BEGIN:VEVENT\r\nATTENDEE:mailto:person@example.com\r\nEND:VEVENT\r\n"
    marked = b"BEGIN:VEVENT\r\nATTENDEE;SCHEDULE-AGENT=CLIENT:mailto:person@example.com\r\nEND:VEVENT\r\n"

    assert destination.put(collection, "event.ics", data) == "created"
    assert destination.update(collection, "event-ref", '"etag-1"', data) is True
    assert client.put_calls == [(collection, "event.ics", marked)]
    assert client.update_calls == [("event-ref", marked, '"etag-1"')]


@pytest.mark.parametrize(
    ("current_data", "preserve"),
    [
        ("ATTENDEE:mailto:person@example.com\n", True),
        ("ATTENDEE;SCHEDULE-AGENT=SERVER:mailto:person@example.com\n", True),
        ("ATTENDEE;SCHEDULE-AGENT=CLIENT:mailto:person@example.com\n", False),
        ("ATTENDEE;SCHEDULE-AGENT=NONE:mailto:person@example.com\n", False),
        ("BEGIN:VEVENT\nSUMMARY:Current\nEND:VEVENT\n", False),
    ],
)
def test_dav_calendar_update_preserves_server_scheduled_properties(current_data, preserve):
    class Client:
        def __init__(self):
            self.update_calls = []

        def get(self, ref):
            return '"etag-current"', current_data

        def update(self, ref, data, etag):
            self.update_calls.append((ref, data, etag))
            return True

    client = Client()
    destination = DavDestination(Endpoint("caldav", url="https://dav.example.test"), "calendars")
    destination.client = client
    data = b"ATTENDEE:mailto:person@example.com\r\n"
    marked = b"ATTENDEE;SCHEDULE-AGENT=CLIENT:mailto:person@example.com\r\n"

    assert destination.update({}, "event-ref", '"etag-1"', data) is True
    expected = data if preserve else marked
    assert client.update_calls == [("event-ref", expected, '"etag-1"')]


def test_dav_calendar_update_marks_new_attendees_only():
    class Client:
        def __init__(self):
            self.update_calls = []

        def get(self, ref):
            return '"etag-current"', "ATTENDEE;SCHEDULE-AGENT=SERVER:mailto:bob@example.org\r\n"

        def update(self, ref, data, etag):
            self.update_calls.append((ref, data, etag))
            return True

    client = Client()
    destination = DavDestination(Endpoint("caldav", url="https://dav.example.test"), "calendars")
    destination.client = client
    data = b"ATTENDEE;CN=Bob:MAILTO:Bob@example.org\r\nATTENDEE;CN=Carol:mailto:carol@example.org\r\n"
    expected = (
        b"ATTENDEE;CN=Bob:MAILTO:Bob@example.org\r\n"
        b"ATTENDEE;CN=Carol;SCHEDULE-AGENT=CLIENT:mailto:carol@example.org\r\n"
    )

    assert destination.update({}, "event-ref", '"etag-1"', data) is True
    assert client.update_calls == [("event-ref", expected, '"etag-1"')]


def test_dav_calendar_update_preserves_percent_encoded_existing_address():
    class Client:
        def __init__(self):
            self.update_calls = []

        def get(self, ref):
            return '"etag-current"', "ATTENDEE:mailto:Bob%40Example.org\r\n"

        def update(self, ref, data, etag):
            self.update_calls.append((ref, data, etag))
            return True

    client = Client()
    destination = DavDestination(Endpoint("caldav", url="https://dav.example.test"), "calendars")
    destination.client = client
    data = b"ATTENDEE:mailto:bob@example.org\r\n"

    assert destination.update({}, "event-ref", '"etag-1"', data) is True
    assert client.update_calls == [("event-ref", data, '"etag-1"')]


def test_dav_contact_destination_writes_data_unchanged():
    class Client:
        def __init__(self):
            self.put_calls = []
            self.update_calls = []

        def put(self, collection, filename, data):
            self.put_calls.append((collection, filename, data))
            return "created"

        def update(self, ref, data, etag):
            self.update_calls.append((ref, data, etag))
            return True

    client = Client()
    destination = DavDestination(Endpoint("carddav", url="https://dav.example.test"), "contacts")
    destination.client = client
    collection = {"href": "https://dav.example.test/addressbook/"}
    data = b"BEGIN:VCARD\r\nATTENDEE:mailto:person@example.com\r\nEND:VCARD\r\n"

    destination.put(collection, "contact.vcf", data)
    destination.update(collection, "contact-ref", '"etag-1"', data)

    assert client.put_calls == [(collection, "contact.vcf", data)]
    assert client.update_calls == [("contact-ref", data, '"etag-1"')]


def test_dav_destination_detects_a_direct_collection_url(monkeypatch):
    collection = {"href": "https://dav.example.test/book/", "displayname": "Book"}

    class Client:
        def __init__(self, *_args):
            pass

        def discover(self):
            return collection["href"], [collection]

    monkeypatch.setattr("emailsync.dav.pipeline.DavClient", Client)
    destination = DavDestination(Endpoint("carddav", url=collection["href"]), "contacts").connect()

    assert destination.direct is True


def test_dav_source_items_mark_multi_object_resources_ambiguous():
    href = "https://dav.example.test/addressbook/multi.vcf"
    etag = '"etag-1"'
    data = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:One\r\nEND:VCARD\r\n"
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-2\r\nFN:Two\r\nEND:VCARD\r\n"
    )

    class Client:
        def list_objects(self, _collection, strict=False):
            return [(href, etag, data)]

    source = DavSource(Endpoint("carddav", url="https://dav.example.test"), "contacts")
    source.client = Client()

    items = source.items(DavScope("Default", {"href": "addressbook"}))

    assert {item.uid for item in items} == {"person-1", "person-2"}
    assert all(item.ref == href and item.etag == etag and item.ambiguous for item in items)


def test_contact_copy_and_rerun_skip_by_uid(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    data = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n"
    item = DavItem("person-1", data, "fp:person")
    state = State({"Default": [item]}, {})
    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert len(state.destination["default"]) == 1
    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert len(state.destination["default"]) == 1
    assert store.get_tasks(job_id)[0]["already"] == 1


def test_dav_scope_prefetches_ledger_rows_in_one_batch(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    items = [_contact(f"person-{i}", f"Person {i}") for i in range(3)]
    state = State({"Default": items}, {})
    calls = []
    ledger_get_many = store.ledger_get_many

    def counted_ledger_get_many(job_id, kind, keys):
        keys = list(keys)
        calls.append(keys)
        return ledger_get_many(job_id, kind, keys)

    store.ledger_get_many = counted_ledger_get_many

    result = migrate(store, job_id, "contacts", state)

    assert result.status == "completed"
    assert calls == [["Default|person-0", "Default|person-1", "Default|person-2"]]


def test_duplicate_dav_uid_refreshes_ledger_after_baseline_write(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = DavItem(
        "person-1",
        _contact("person-1", "One").data,
        "fp:One",
        ref="default/person-1.vcf",
        etag='"etag-original"',
    )
    changed = _contact("person-1", "Changed")
    state = State({"Default": [original, changed]}, {"default": [original]})
    options = Options(update_changed_items=True, workers=1, verify=False)
    store.ledger_mark(
        job_id,
        "contacts",
        "Default|person-1",
        db.DONE,
        match_key=original.uid,
        targets=["Default"],
        dest_ref=original.ref,
    )

    calls = []
    ledger_get_many = store.ledger_get_many

    def counted_ledger_get_many(job_id, kind, keys):
        keys = list(keys)
        calls.append(keys)
        return ledger_get_many(job_id, kind, keys)

    store.ledger_get_many = counted_ledger_get_many

    result = migrate(store, job_id, "contacts", state, options)

    assert result.status == "completed"
    assert calls == [
        ["Default|person-1", "Default|person-1"],
        ["Default|person-1"],
        ["Default|person-1"],
    ]
    assert len(state.update_calls) == 1
    assert state.destination["default"][0].data == changed.data


def _contact(uid, name, phone=True, note=""):
    lines = ["BEGIN:VCARD", "VERSION:3.0", f"UID:{uid}", f"FN:{name}"]
    if phone:
        lines.append("TEL;TYPE=WORK:+1-555-0100")
    if note:
        lines.append(f"NOTE:{note}")
    lines.append("END:VCARD")
    data = ("\r\n".join(lines) + "\r\n").encode()
    return DavItem(uid, data, f"fp:{name}")


def _baseline(row):
    import json

    return json.loads(row["info"])


def test_changed_source_contact_is_updated_once_with_new_baseline(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "One Changed", phone=False, note="Updated")
    state = State({"Default": [original]}, {})

    assert migrate(store, job_id, "contacts", state).status == "completed"
    first_row = store.ledger_items(job_id, "contacts", limit=None)[0]
    old_hash = _baseline(first_row)["hash"]

    state.items_by_scope["Default"] = [changed]
    assert migrate(store, job_id, "contacts", state).status == "completed"
    second_task = store.get_tasks(job_id)[0]
    second_row = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert state.put_calls == 1
    assert len(state.update_calls) == 1
    assert second_task["updated"] == 1
    assert (
        second_task["already"] + second_task["copied"] + second_task["skipped"] + second_task["failed"]
        == second_task["total"]
    )
    assert state.destination["default"][0].data == changed.data
    assert _baseline(second_row)["hash"] != old_hash

    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert store.get_tasks(job_id)[0]["updated"] == 0
    assert len(state.update_calls) == 1


def test_changed_contact_uses_baseline_fingerprint_when_destination_uid_is_missing(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "One Changed", phone=False, note="Updated")
    destination_item = DavItem(
        "ews-item-id",
        original.data,
        original.fingerprint,
        ref="ews-item-id",
        etag='"etag-1"',
    )
    state = State({"Default": [original]}, {"default": [destination_item]})

    assert migrate(store, job_id, "contacts", state).status == "completed"
    state.items_by_scope["Default"] = [changed]

    result = migrate(store, job_id, "contacts", state)

    assert result.status == "completed"
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert state.update_calls[0][:2] == ("ews-item-id", '"etag-1"')
    assert state.destination["default"][0].data == changed.data


def test_changed_contact_does_not_update_carddav_item_by_fingerprint_alone(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "One Changed", phone=False, note="Updated")
    destination_item = DavItem(
        "carddav-uid",
        original.data,
        original.fingerprint,
        ref="contact.vcf",
        etag='"etag-1"',
    )
    state = State({"Default": [original]}, {"default": [destination_item]})
    logs = []

    assert migrate(store, job_id, "contacts", state).status == "completed"
    state.items_by_scope["Default"] = [changed]

    result = migrate(store, job_id, "contacts", state, log=lambda level, message: logs.append(message))

    assert result.status == "completed"
    task = store.get_tasks(job_id)[0]
    assert task["updated"] == 0
    assert state.update_calls == []
    assert state.destination["default"][0].data == original.data
    assert any("1 changed item(s) weren't found" in message for message in logs)


def test_updated_contact_releases_old_fingerprint_for_later_source_item(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "Alice")
    changed = _contact("person-1", "Bob")
    new_item = _contact("person-2", "Alice")
    state = State({"Default": [original]}, {})
    single_worker = Options(workers=1)

    assert migrate(store, job_id, "contacts", state, single_worker).status == "completed"
    state.destination["default"][0].fingerprint = original.fingerprint
    state.items_by_scope["Default"] = [changed, new_item]

    result = migrate(store, job_id, "contacts", state, single_worker)

    assert result.status == "completed"
    task = store.get_tasks(job_id)[0]
    assert task["updated"] == 1
    assert task["copied"] == 1
    assert state.put_calls == 2
    assert {item.uid for item in state.destination["default"]} == {"person-1", "person-2"}


def test_legacy_ledger_info_is_upgraded_before_later_source_change(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "One Changed")
    state = State({"Default": [original]}, {})
    assert migrate(store, job_id, "contacts", state).status == "completed"

    row = store.ledger_items(job_id, "contacts", limit=None)[0]
    legacy_fp = _baseline(row)["fp"]
    store.ledger_mark(job_id, "contacts", row["source_key"], row["status"], info=legacy_fp)
    assert migrate(store, job_id, "contacts", state).status == "completed"
    upgraded = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert store.get_tasks(job_id)[0]["already"] == 1
    assert _baseline(upgraded)["hash"]
    assert state.update_calls == []

    state.items_by_scope["Default"] = [changed]
    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert len(state.update_calls) == 1
    assert store.get_tasks(job_id)[0]["updated"] == 1


def test_preseeded_item_gets_baseline_then_updates_on_later_change(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "One Changed", phone=False)
    state = State(
        {"Default": [original]},
        {
            "default": [
                DavItem(
                    original.uid,
                    original.data,
                    original.fingerprint,
                    ref="default/person-1.vcf",
                    etag='"preseed"',
                )
            ]
        },
    )

    assert migrate(store, job_id, "contacts", state).status == "completed"
    row = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert row["status"] == db.SKIPPED
    assert _baseline(row)["hash"]
    assert state.update_calls == []

    state.items_by_scope["Default"] = [changed]
    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert len(state.update_calls) == 1
    assert store.get_tasks(job_id)[0]["updated"] == 1


def test_dtstamp_only_change_does_not_update_destination(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original_data = (
        b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nDTSTAMP:20240101T000000Z\r\nFN:One\r\nEND:VCARD\r\n"
    )
    changed_data = original_data.replace(b"20240101", b"20250101")
    state = State(
        {"Default": [DavItem("person-1", original_data, "fp:one")]},
        {},
    )
    assert migrate(store, job_id, "contacts", state).status == "completed"
    state.items_by_scope["Default"] = [DavItem("person-1", changed_data, "fp:one")]

    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert state.update_calls == []
    assert store.get_tasks(job_id)[0]["already"] == 1


def test_changed_item_missing_by_uid_warns_without_recreating(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    state = State({"Default": [original]}, {})
    assert migrate(store, job_id, "contacts", state).status == "completed"
    state.destination["default"].clear()
    state.items_by_scope["Default"] = [_contact("person-1", "Changed")]
    logs = []

    assert (
        migrate(
            store, job_id, "contacts", state, log=lambda level, message: logs.append((level, message))
        ).status
        == "completed"
    )
    task = store.get_tasks(job_id)[0]
    assert task["already"] == 1
    assert task["updated"] == 0
    assert state.put_calls == 1
    assert state.update_calls == []
    assert (
        "warning",
        "1 changed item(s) weren't found in the destination by UID; they weren't updated",
    ) in logs


def test_update_conflict_keeps_baseline_and_retries_on_next_run(tmp_path):
    from emailsync.errors import PermanentError

    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "Changed")
    state = State({"Default": [original]}, {})
    assert migrate(store, job_id, "contacts", state).status == "completed"
    row = store.ledger_items(job_id, "contacts", limit=None)[0]
    old_hash = _baseline(row)["hash"]
    state.items_by_scope["Default"] = [changed]
    state.update_results = [False]

    assert migrate(store, job_id, "contacts", state).status == "completed"
    conflicted = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert _baseline(conflicted)["hash"] == old_hash
    assert conflicted["error"] == "destination changed during the run; will retry"
    assert store.get_tasks(job_id)[0]["updated"] == 0

    state.update_results = [PermanentError("temporary update failure"), True]
    result = migrate(store, job_id, "contacts", state)
    assert result.status == "completed_with_errors"
    failed = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert _baseline(failed)["hash"] == old_hash
    assert store.get_tasks(job_id)[0]["failed"] == 0
    assert store.get_tasks(job_id)[0]["updated"] == 0

    assert migrate(store, job_id, "contacts", state).status == "completed"
    successful = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert _baseline(successful)["hash"] != old_hash
    assert store.get_tasks(job_id)[0]["updated"] == 1


def test_transient_changed_item_update_is_counted_as_retryable(tmp_path, monkeypatch):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "Changed")
    state = State({"Default": [original]}, {})
    assert migrate(store, job_id, "contacts", state).status == "completed"
    row = store.ledger_items(job_id, "contacts", limit=None)[0]
    old_hash = _baseline(row)["hash"]
    state.items_by_scope["Default"] = [changed]
    state.update_results = [TransientError("temporary update failure") for _ in range(MAX_ATTEMPTS)]
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)

    result = migrate(store, job_id, "contacts", state)

    assert result.status == "completed_with_errors"
    assert result.retryable == 1
    failed = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert _baseline(failed)["hash"] == old_hash
    assert failed["error"] == "temporary update failure"
    assert len(state.update_calls) == MAX_ATTEMPTS


def test_update_option_off_and_dry_run_do_not_write_destination_or_ledger(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    original = _contact("person-1", "One")
    changed = _contact("person-1", "Changed")
    state = State({"Default": [original]}, {})
    assert migrate(store, job_id, "contacts", state).status == "completed"
    row = store.ledger_items(job_id, "contacts", limit=None)[0]
    old_info = row["info"]
    state.items_by_scope["Default"] = [changed]

    assert (
        migrate(store, job_id, "contacts", state, Options(update_changed_items=False)).status == "completed"
    )
    assert store.get_tasks(job_id)[0]["updated"] == 0
    assert state.update_calls == []

    assert migrate(store, job_id, "contacts", state, Options(dry_run=True)).status == "completed"
    assert store.get_tasks(job_id)[0]["updated"] == 1
    assert store.ledger_items(job_id, "contacts", limit=None)[0]["info"] == old_info
    assert state.update_calls == []


def test_upload_response_loss_is_safe_to_resume(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    data = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n"
    state = State({"Default": [DavItem("person-1", data, "fp:person")]}, {}, fail_after_put=True)
    result = migrate(store, job_id, "contacts", state)
    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert len(state.destination["default"]) == 1
    assert migrate(store, job_id, "contacts", state).status == "completed"
    assert len(state.destination["default"]) == 1


def test_pause_during_dav_copy_does_not_record_item_failure(tmp_path, monkeypatch):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    state = State({"Default": [_contact("person-1", "Person")]}, {})
    control = StopAfterThrottleControl()

    def throttled_put(_destination, *_args):
        raise ThrottledError("slow down", 30)

    monkeypatch.setattr(Destination, "put", throttled_put)

    result = migrate(store, job_id, "contacts", state, control=control)

    assert result.status == "paused"
    assert store.get_tasks(job_id)[0]["failed"] == 0
    row = store.ledger_items(job_id, "contacts", limit=None)[0]
    assert row["status"] == db.UPLOADING
    assert not any(event["level"] == "error" for event in store.get_events(job_id))


def test_transient_dav_put_failures_are_counted_as_retryable(tmp_path, monkeypatch):
    store = db.Store(tmp_path / "transient-contacts.db")
    job_id = store.create_job("contacts", {}, None)
    data = b"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:person-1\r\nFN:Person\r\nEND:VCARD\r\n"
    state = State(
        {"Default": [DavItem("person-1", data, "fp:person")]},
        {},
        put_errors=[TransientError("temporary upload failure") for _ in range(MAX_ATTEMPTS)],
    )
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)

    result = migrate(store, job_id, "contacts", state)

    assert result.status == "completed_with_errors"
    assert result.retryable == 1


def test_calendar_target_matches_display_name_case_insensitively(tmp_path):
    store = db.Store(tmp_path / "calendar.db")
    job_id = store.create_job("calendar", {}, None)
    data = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    scope_item = DavItem("event-1", data, "fp:event")
    state = State(
        {"personal": [scope_item]},
        {},
        collections=[{"href": "personal", "displayname": "Personal"}],
    )
    assert migrate(store, job_id, "calendars", state).status == "completed"
    assert store.ledger_items(job_id, "calendars")[0]["targets"] == ["Personal"]


def test_direct_collection_destination_is_reused_for_contacts(tmp_path):
    store = db.Store(tmp_path / "direct-collection.db")
    job_id = store.create_job("contacts", {}, None)
    item = _contact("person-1", "Person")
    collection = {"href": "direct-book", "displayname": "Specific Book"}
    state = State(
        {"Source Book": [item]},
        {},
        collections=[collection],
        direct=True,
    )

    result = migrate(
        store,
        job_id,
        "contacts",
        state,
        Options(address_book_map={"Source Book": "Another Book"}),
    )

    assert result.status == "completed"
    assert state.create_calls == 0
    assert len(state.destination["direct-book"]) == 1
    assert store.ledger_items(job_id, "contacts")[0]["targets"] == ["Specific Book"]


def test_excluded_calendar_is_not_scanned_or_copied(tmp_path):
    store = db.Store(tmp_path / "excluded-calendar.db")
    job_id = store.create_job("calendar", {}, None)
    state = State({"Skip": [DavItem("event-1", b"calendar event", "event-fingerprint")]}, {})
    logs = []

    result = migrate(
        store,
        job_id,
        "calendars",
        state,
        Options(exclude_calendars=["Skip"]),
        log=lambda level, message: logs.append((level, message)),
    )

    assert result.status == "completed"
    assert state.put_calls == 0
    assert state.create_calls == 0
    assert store.get_tasks(job_id)[0]["total"] == 0
    assert ("info", "Skipped 1 excluded calendars collection(s)") in logs


def test_mapped_calendar_is_created_and_used(tmp_path):
    store = db.Store(tmp_path / "mapped-calendar.db")
    job_id = store.create_job("calendar", {}, None)
    item = DavItem("event-1", b"calendar event", "event-fingerprint")
    state = State({"Team": [item]}, {})

    result = migrate(store, job_id, "calendars", state, Options(calendar_map={"Team": " Shared "}))

    assert result.status == "completed"
    assert state.create_calls == 1
    assert len(state.destination["shared"]) == 1
    assert store.ledger_items(job_id, "calendars")[0]["targets"] == ["Shared"]


def test_contacts_create_a_same_name_destination_for_each_source_book(tmp_path):
    store = db.Store(tmp_path / "same-name-books.db")
    job_id = store.create_job("contacts", {}, None)
    first = DavItem("person-1", b"contact 1", "fingerprint-1")
    second = DavItem("person-2", b"contact 2", "fingerprint-2")
    state = State({"Work": [first], "Personal": [second]}, {})

    result = migrate(store, job_id, "contacts", state, Options())

    assert result.status == "completed"
    assert state.create_calls == 2
    assert set(state.destination) == {"work", "personal"}
    assert {row["targets"][0] for row in store.ledger_items(job_id, "contacts", limit=None)} == {
        "Work",
        "Personal",
    }


def test_refused_contact_collection_uses_single_existing_book_once_per_target(tmp_path):
    store = db.Store(tmp_path / "refused-single-address-book.db")
    job_id = store.create_job("contacts", {}, None)
    state = State(
        {
            "Work": [DavItem("work-person", b"work contact", "work-fingerprint")],
            "Personal": [DavItem("personal-person", b"personal contact", "personal-fingerprint")],
        },
        {},
        collections=[{"href": "existing", "displayname": "Existing Book"}],
        create_errors=[CollectionCreateRefused("refused")],
    )
    logs = []

    result = migrate(
        store,
        job_id,
        "contacts",
        state,
        Options(address_book_map={"Work": "Imported", "Personal": "Imported"}),
        log=lambda level, message: logs.append((level, message)),
    )

    assert result.status == "completed"
    assert state.create_calls == 1
    assert [item.uid for item in state.destination["existing"]] == ["work-person", "personal-person"]
    assert (
        logs.count(
            (
                "warning",
                "Destination can't create address book 'Imported'; copying 'Work' contacts into "
                "'Existing Book' instead",
            )
        )
        == 1
    )
    assert (
        logs.count(
            (
                "warning",
                "Destination can't create address book 'Imported'; copying 'Personal' contacts into "
                "'Existing Book' instead",
            )
        )
        == 1
    )


def test_refused_contact_collection_with_multiple_books_fails_only_its_scope(tmp_path):
    store = db.Store(tmp_path / "refused-multiple-address-books.db")
    job_id = store.create_job("contacts", {}, None)
    state = State(
        {
            "Unmapped": [DavItem("failed-person", b"failed contact", "failed-fingerprint")],
            "Existing One": [DavItem("copied-person", b"copied contact", "copied-fingerprint")],
        },
        {},
        collections=[
            {"href": "existing-one", "displayname": "Existing One"},
            {"href": "existing-two", "displayname": "Existing Two"},
        ],
        create_errors=[CollectionCreateRefused("raw refusal")],
    )
    logs = []

    result = migrate(
        store,
        job_id,
        "contacts",
        state,
        log=lambda level, message: logs.append((level, message)),
    )

    message = (
        "Destination refused to create address book 'Unmapped'. Create it on the destination, or "
        "map 'Unmapped' to an existing one in the job's collection options."
    )
    rows = {row["match_key"]: row for row in store.ledger_items(job_id, "contacts", limit=None)}
    failed = rows["failed-person"]
    copied = rows["copied-person"]
    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert state.create_calls == 1
    assert state.destination["existing-one"][0].uid == "copied-person"
    assert failed["status"] == db.FAILED
    assert failed["error"] == message
    assert copied["status"] == db.DONE
    assert ("error", message) in logs
    assert store.get_tasks(job_id)[0]["failed"] == 1
    assert store.get_tasks(job_id)[0]["status"] == "completed_with_errors"


def test_refused_contact_collection_with_no_books_fails_scope(tmp_path):
    store = db.Store(tmp_path / "refused-no-address-books.db")
    job_id = store.create_job("contacts", {}, None)
    state = State(
        {"Work": [DavItem("person-1", b"contact", "contact-fingerprint")]},
        {},
        collections=[],
        create_errors=[CollectionCreateRefused("raw refusal")],
    )

    result = migrate(store, job_id, "contacts", state)

    [failed] = store.ledger_items(job_id, "contacts", limit=None)
    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert state.create_calls == 1
    assert failed["status"] == db.FAILED
    assert failed["error"] == (
        "Destination refused to create address book 'Work'. Create it on the destination, or map "
        "'Work' to an existing one in the job's collection options."
    )


def test_refused_calendar_collection_fails_with_collection_guidance(tmp_path):
    store = db.Store(tmp_path / "refused-calendar.db")
    job_id = store.create_job("calendars", {}, None)
    state = State(
        {"Team": [DavItem("event-1", b"calendar event", "event-fingerprint")]},
        {},
        collections=[],
        create_errors=[CollectionCreateRefused("raw refusal")],
    )

    result = migrate(store, job_id, "calendars", state)

    message = (
        "Destination refused to create calendar 'Team'. Create it on the destination, or map 'Team' "
        "to an existing one in the job's collection options."
    )
    [failed] = store.ledger_items(job_id, "calendars", limit=None)
    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert state.create_calls == 1
    assert failed["status"] == db.FAILED
    assert failed["error"] == message


def test_two_way_contact_collection_refusal_does_not_use_single_book_fallback(tmp_path):
    store = db.Store(tmp_path / "refused-two-way-address-book.db")
    job_id = store.create_job("contacts", {}, None)
    state = State(
        {"Work": [DavItem("person-1", b"contact", "contact-fingerprint")]},
        {},
        collections=[{"href": "existing", "displayname": "Existing Book"}],
        create_errors=[CollectionCreateRefused("raw refusal")],
    )

    result = migrate(
        store,
        job_id,
        "contacts",
        state,
        Options(two_way=True, sync_interval_minutes=15),
    )

    [failed] = store.ledger_items(job_id, "contacts", limit=None)
    assert result.status == "completed_with_errors"
    assert result.retryable == 0
    assert state.create_calls == 1
    assert state.destination == {}
    assert failed["status"] == db.FAILED
    assert failed["error"] == (
        "Destination refused to create address book 'Work'. Create it on the destination, or map "
        "'Work' to an existing one in the job's collection options."
    )


def test_fingerprint_match_can_skip_dav_object(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    item = DavItem("new-uid", b"vcard", "same-fingerprint")
    state = State({"Default": [item]}, {"default": [DavItem("existing", b"existing", "same-fingerprint")]})
    result = migrate(store, job_id, "contacts", state, Options(dav_match_fingerprint=True))
    assert result.status == "completed"
    assert len(state.destination["default"]) == 1
    assert store.ledger_items(job_id, "contacts")[0]["status"] == db.SKIPPED


def test_dav_dry_run_does_not_write_and_real_run_copies_missing_items(tmp_path):
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    copy_item = DavItem("new", b"new contact", "new-fingerprint")
    skipped_item = DavItem("existing", b"existing contact", "existing-fingerprint")
    state = State(
        {"Default": [copy_item, skipped_item]},
        {"default": [DavItem("existing", b"old contact", "existing-fingerprint")]},
    )

    dry_run_result = migrate(store, job_id, "contacts", state, Options(dry_run=True))
    dry_run_task = store.get_tasks(job_id)[0]
    assert dry_run_result.status == "completed"
    assert dry_run_task["copied"] == 1
    assert dry_run_task["skipped"] == 1
    assert state.put_calls == 0
    assert state.create_calls == 0
    assert store.ledger_items(job_id, "contacts", limit=None) == []
    assert len(state.destination["default"]) == 1

    real_run_result = migrate(store, job_id, "contacts", state, Options())
    real_run_task = store.get_tasks(job_id)[0]
    assert real_run_result.status == "completed"
    assert real_run_task["copied"] == 1
    assert real_run_task["skipped"] == 1
    assert state.put_calls == 1
    assert len(state.destination["default"]) == 2
    assert len(store.ledger_items(job_id, "contacts", limit=None)) == 2


def test_dav_dry_run_missing_collection_does_not_request_home(tmp_path):
    store = db.Store(tmp_path / "calendar.db")
    job_id = store.create_job("calendar", {}, None)
    item = DavItem("event-1", b"calendar event", "event-fingerprint")
    state = State({"Personal": [item]}, {}, collections=[])

    result = migrate(store, job_id, "calendars", state, Options(dry_run=True))

    assert result.status == "completed"
    assert store.get_tasks(job_id)[0]["copied"] == 1
    assert state.item_requests == []
    assert state.create_calls == 0
    assert state.put_calls == 0
    assert store.ledger_items(job_id, "calendars", limit=None) == []


def test_ews_dav_dry_run_missing_collection_has_target(tmp_path):
    store = db.Store(tmp_path / "ews-dry-run.db")
    job_id = store.create_job("EWS", {}, None)
    migration = DavMigration(
        store,
        job_id,
        "contacts",
        config("contacts", Options(dry_run=True)),
        RunControl(),
    )
    destination = EwsContactsDestination(Endpoint("ews"), "contacts")
    destination.collections = []

    target = migration._target_for(
        destination,
        DavScope("Work", {"href": "source", "displayname": "Work"}),
    )

    assert destination.home == "ews://contacts"
    assert target == {"href": "ews://contacts#dry-run:work", "displayname": "Work"}


def test_dav_dry_run_missing_calendars_use_independent_indexes(tmp_path):
    store = db.Store(tmp_path / "calendar.db")
    job_id = store.create_job("calendar", {}, None)
    item = DavItem("same-event", b"calendar event", "event-fingerprint")
    state = State({"Personal": [item], "Work": [item]}, {}, collections=[])

    result = migrate(store, job_id, "calendars", state, Options(dry_run=True))

    assert result.status == "completed"
    task = store.get_tasks(job_id)[0]
    assert task["copied"] == 2
    assert task["skipped"] == 0
    assert state.item_requests == []
    assert state.create_calls == 0
    assert state.put_calls == 0
    assert store.ledger_items(job_id, "calendars", limit=None) == []


def test_dav_dry_run_case_variant_calendars_share_index(tmp_path):
    store = db.Store(tmp_path / "calendar.db")
    job_id = store.create_job("calendar", {}, None)
    item = DavItem("same-event", b"calendar event", "event-fingerprint")
    state = State({"Work": [item], "work": [item]}, {}, collections=[])

    result = migrate(store, job_id, "calendars", state, Options(dry_run=True))

    assert result.status == "completed"
    task = store.get_tasks(job_id)[0]
    assert task["copied"] == 1
    assert task["skipped"] == 1
    assert state.item_requests == []
    assert state.create_calls == 0
    assert state.put_calls == 0
    assert store.ledger_items(job_id, "calendars", limit=None) == []


def test_jmap_dav_dry_run_with_no_collections_does_not_request_home(tmp_path, monkeypatch):
    calls = []

    class JmapClient:
        session = {"capabilities": {"urn:ietf:params:jmap:contacts:parse": {}}}
        account_id = "account"
        max_objects_in_get = 500

        def __init__(self, _endpoint):
            pass

        def connect(self, _capability):
            return self

        def call(self, methods, using=None):
            calls.extend(method[0] for method in methods)
            return [[methods[0][0], {"list": []}, methods[0][2]]]

        def close(self):
            pass

        def upload(self, *_args):
            raise AssertionError("dry run must not upload")

    monkeypatch.setattr("emailsync.dav.jmap_dest.JmapClient", JmapClient)
    store = db.Store(tmp_path / "contacts.db")
    job_id = store.create_job("contacts", {}, None)
    item = DavItem("person-1", b"contact", "contact-fingerprint")
    state = State({"Default": [item]}, {})
    job_config = config("contacts", Options(dry_run=True))
    job_config.endpoints["contacts"]["dest"] = Endpoint("jmap", url="https://jmap.example", username="alice")
    migration = DavMigration(
        store,
        job_id,
        "contacts",
        job_config,
        RunControl(),
        source_factory=lambda ep, kind: Source(state, ep, kind),
        dest_factory=JmapDavDestination,
    )

    result = migration.run()

    assert result.status == "completed"
    assert store.get_tasks(job_id)[0]["copied"] == 1
    assert calls == ["AddressBook/get"]
    assert store.ledger_items(job_id, "contacts", limit=None) == []


def test_two_way_dav_baselines_reconciles_edits_and_pairs_new_copies(tmp_path):
    store = db.Store(tmp_path / "two-way.db")
    job_id = store.create_job("two-way contacts", {}, None)
    original = DavItem("person-1", b"BEGIN:VCARD\nUID:person-1\nFN:Before\nEND:VCARD\n", "before")
    state = State({"Default": [original]}, {})
    options = Options(two_way=True, sync_interval_minutes=15, verify=False)

    result = migrate(store, job_id, "contacts", state, options)

    assert result.status == "completed"
    assert store.get_task_baseline(job_id, "contacts") is not None
    pairs = store.dav_pairs_get_all(job_id, "contacts")
    assert pairs["Default|person-1"]["state"] == "synced"
    assert state.update_calls == []

    changed = DavItem("person-1", b"BEGIN:VCARD\nUID:person-1\nFN:After\nEND:VCARD\n", "after")
    state.items_by_scope["Default"] = [changed]
    result = migrate(store, job_id, "contacts", state, options)

    assert result.status == "completed"
    assert len(state.update_calls) == 1
    assert state.destination["default"][0].data == changed.data

    new_item = DavItem("person-2", b"BEGIN:VCARD\nUID:person-2\nFN:New\nEND:VCARD\n", "new")
    state.items_by_scope["Default"].append(new_item)
    result = migrate(store, job_id, "contacts", state, options)

    assert result.status == "completed"
    assert state.put_calls == 2
    assert "Default|person-2" in store.dav_pairs_get_all(job_id, "contacts")
    assert len(state.update_calls) == 1


def test_dav_deleted_source_item_can_be_readded_and_copied_again(tmp_path):
    store = db.Store(tmp_path / "dav-readded.db")
    job_id = store.create_job("two-way contacts", {}, None)
    original = DavItem(
        "person-1",
        b"BEGIN:VCARD\nUID:person-1\nFN:Person\nEND:VCARD\n",
        "person",
        ref="source:Default/person-1.vcf",
        etag='"source-1"',
    )
    anchor = DavItem(
        "anchor",
        b"BEGIN:VCARD\nUID:anchor\nFN:Anchor\nEND:VCARD\n",
        "anchor",
        ref="source:Default/anchor.vcf",
        etag='"source-2"',
    )
    state = State({"Default": [original, anchor]}, {})
    options = Options(two_way=True, sync_interval_minutes=15, verify=False)
    assert migrate(store, job_id, "contacts", state, options).status == "completed"

    key = "Default|person-1"
    assert store.ledger_get_many(job_id, "contacts", [key])
    state.destination["default"] = [item for item in state.destination["default"] if item.uid != "person-1"]
    assert migrate(store, job_id, "contacts", state, options).status == "completed"

    assert all(item.uid != "person-1" for item in state.items_by_scope["Default"])
    assert key not in store.dav_pairs_get_all(job_id, "contacts")
    assert store.ledger_get_many(job_id, "contacts", [key]) == {}
    assert any(item["key"] == key for item in store.dav_deleted_list(job_id, "contacts"))

    state.items_by_scope["Default"].append(original)
    previous_puts = state.put_calls
    assert migrate(store, job_id, "contacts", state, options).status == "completed"

    assert state.put_calls == previous_puts + 1
    assert any(item.uid == "person-1" for item in state.destination["default"])
    assert store.dav_pairs_get_all(job_id, "contacts")[key]["state"] == "synced"
    assert store.ledger_get_many(job_id, "contacts", [key])[key]["status"] == db.DONE
