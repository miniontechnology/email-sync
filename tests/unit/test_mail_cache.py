from emailsync import db
from emailsync.config import Settings
from emailsync.connectors import imap
from emailsync.connectors.jmap import JmapError
from emailsync.crypto import SecretBox
from emailsync.jobs.manager import JobManager
from emailsync.mail.cache import MailCache
from emailsync.mail.dest import INDEX_BATCH, ImapDest, JmapDest
from emailsync.mail.folders import Folder
from emailsync.mail.index import DestIndex
from emailsync.mail.source import ImapSource, Scope
from emailsync.mail.state import normalize_flags
from emailsync.options import Endpoint, JobConfig, Options


def _header(message_id):
    return (
        f"Message-ID: <{message_id}>\r\n"
        "Date: Tue, 01 Jan 2019 12:00:00 +0000\r\n"
        "From: sender@example.test\r\nTo: receiver@example.test\r\n"
        f"Subject: {message_id}\r\n\r\n"
    ).encode()


class FakeImap:
    def __init__(self, uidvalidity=1, highestmodseq=1, condstore=True, nomodseq=False):
        self.uidvalidity = uidvalidity
        self.highestmodseq = highestmodseq
        self.condstore = condstore
        self.nomodseq = nomodseq
        self.messages = {
            1: {
                "header": _header("one@example.test"),
                "flags": ("\\Seen",),
                "labels": [],
                "modseq": highestmodseq,
            }
        }
        self.header_fetches = 0
        self.flag_fetches = 0
        self.flag_fetch_calls = []
        self.changed_fetches = 0
        self.selected_info = {}
        self.selected = None

    def select(self, _name, readonly=True):
        self.selected = _name
        self.selected_info = {
            "uidvalidity": self.uidvalidity,
            "highestmodseq": self.highestmodseq,
            "nomodseq": self.nomodseq,
            "permanentflags": set(),
        }
        return self.selected_info

    def ensure_selected(self, name, readonly=True):
        if self.selected != name:
            return self.select(name, readonly)
        return self.selected_info

    def search_uids(self, _since=None):
        return sorted(self.messages)

    def fetch_meta(self, uids, gmail=False):
        self.header_fetches += len(uids)
        return {
            uid: {**self.messages[uid], "internaldate": None, "size": 1, "gm_msgid": None}
            for uid in uids
            if uid in self.messages
        }

    def fetch_state(self, uids, gmail=False):
        self.flag_fetches += len(uids)
        self.flag_fetch_calls.append(list(uids))
        return {
            uid: {"flags": self.messages[uid]["flags"], "labels": self.messages[uid]["labels"]}
            for uid in uids
            if uid in self.messages
        }

    def fetch_changed_state(self, modseq, gmail=False):
        self.changed_fetches += 1
        return {
            uid: {"flags": data["flags"], "labels": data["labels"]}
            for uid, data in self.messages.items()
            if data["modseq"] > modseq
        }


def _job(store):
    return store.create_job("cache test", {}, None)


def _dest(store, job_id, conn, full, log=None):
    dest = ImapDest(Endpoint("imap", host="dest.example"), Options())
    dest.conn = conn
    dest.folders = {"INBOX": Folder("INBOX")}
    dest.cache = MailCache(store, job_id, "dest", full=full, log=log)
    return dest


def test_imap_destination_reuses_headers_and_tracks_external_additions_and_removals(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    conn = FakeImap()

    first = DestIndex()
    _dest(store, job_id, conn, True).index_folder("INBOX", first)
    assert conn.header_fetches == 1

    second = DestIndex()
    _dest(store, job_id, conn, False).index_folder("INBOX", second)
    assert conn.header_fetches == 1
    assert conn.changed_fetches == 1
    assert second.size() == 1

    conn.messages[2] = {
        "header": _header("external@example.test"),
        "flags": (),
        "labels": [],
        "modseq": 2,
    }
    conn.highestmodseq = 2
    third = DestIndex()
    _dest(store, job_id, conn, False).index_folder("INBOX", third)
    assert conn.header_fetches == 2
    assert third.count("INBOX", "mid:external@example.test") == 1

    del conn.messages[1]
    conn.highestmodseq = 3
    fourth = DestIndex()
    _dest(store, job_id, conn, False).index_folder("INBOX", fourth)
    assert fourth.count("INBOX", "mid:one@example.test") == 0
    assert set(store.get_mail_cache_items(job_id, "dest", "INBOX")) == {"2"}


def test_imap_destination_rebuilds_after_uidvalidity_reset(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    conn = FakeImap()
    _dest(store, job_id, conn, True).index_folder("INBOX", DestIndex())

    conn.uidvalidity = 2
    index = DestIndex()
    _dest(store, job_id, conn, False).index_folder("INBOX", index)

    assert conn.header_fetches == 2
    assert index.copies("mid:one@example.test")[0].ref == "INBOX:2:1"


def test_full_check_replaces_the_previous_folder_cache(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    conn = FakeImap()
    _dest(store, job_id, conn, False).index_folder("INBOX", DestIndex())
    store.commit_mail_cache(
        job_id,
        "dest",
        "INBOX",
        uidvalidity=1,
        items=[("99", "mid:stale@example.test", {"flags": []})],
    )

    _dest(store, job_id, conn, True).index_folder("INBOX", DestIndex())

    assert set(store.get_mail_cache_items(job_id, "dest", "INBOX")) == {"1"}


def test_ledger_reset_clears_both_mail_cache_sides(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    for side in ("source", "dest"):
        store.commit_mail_cache(job_id, side, "INBOX", uidvalidity=1, items=[("1", "mid:one", {"flags": []})])

    store.ledger_reset(job_id, "contacts")

    assert store.get_mail_cache_folder(job_id, "source", "INBOX") is None
    assert store.get_mail_cache_folder(job_id, "dest", "INBOX") is None


def test_imap_destination_uses_full_flags_fetch_when_modseq_is_untrusted(tmp_path):
    cases = (
        ({"highestmodseq": 0}, "server change counter went backwards"),
        ({"nomodseq": True}, "server doesn't support change tracking"),
        ({"condstore": False}, "server doesn't support change tracking"),
    )
    for changed, reason in cases:
        store = db.Store(tmp_path / f"{changed}.db")
        job_id = _job(store)
        conn = FakeImap()
        _dest(store, job_id, conn, True).index_folder("INBOX", DestIndex())
        for key, value in changed.items():
            setattr(conn, key, value)
        index = DestIndex()
        events = []
        _dest(store, job_id, conn, False, log=events.append).index_folder("INBOX", index)
        assert conn.header_fetches == 1
        assert conn.flag_fetches == 1
        assert index.size() == 1
        assert len(events) == 1
        assert reason in events[0]


def test_imap_destination_batches_untracked_flag_fetches_in_uid_order(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    count = INDEX_BATCH + 17
    conn = FakeImap(condstore=False)
    conn.messages = {
        uid: {
            "header": _header(f"message-{uid}@example.test"),
            "flags": ("\\Seen",) if uid % 2 == 0 else ("\\Flagged",),
            "labels": [],
            "modseq": 1,
        }
        for uid in range(1, count + 1)
    }
    _dest(store, job_id, conn, True).index_folder("INBOX", DestIndex())

    index = DestIndex()
    _dest(store, job_id, conn, False).index_folder("INBOX", index)

    assert conn.flag_fetch_calls
    assert all(0 < len(batch) <= INDEX_BATCH for batch in conn.flag_fetch_calls)
    assert all(batch == sorted(batch) for batch in conn.flag_fetch_calls)
    assert [uid for batch in conn.flag_fetch_calls for uid in batch] == list(range(1, count + 1))
    assert index.size() == count
    for uid in range(1, count + 1):
        expected_flags = ("\\Seen",) if uid % 2 == 0 else ("\\Flagged",)
        key = f"mid:message-{uid}@example.test"
        assert index.copies(key)[0].flags == normalize_flags(expected_flags)


def test_imap_source_falls_back_when_change_tracking_is_untrusted(tmp_path):
    cases = (
        ({"highestmodseq": 0}, "server change counter went backwards"),
        ({"nomodseq": True}, "server doesn't support change tracking"),
        ({"condstore": False}, "server doesn't support change tracking"),
    )
    for changed, reason in cases:
        store = db.Store(tmp_path / f"source-{changed}.db")
        job_id = _job(store)
        conn = FakeImap()
        source = ImapSource(Endpoint("imap", host="source.example"), Options())
        source.conn = conn
        source.cache = MailCache(store, job_id, "source", full=True)
        scope = Scope("INBOX", "INBOX")
        source.open_scope(scope)
        source.fetch_state(scope, [1])
        for key, value in changed.items():
            setattr(conn, key, value)
        events = []
        source.cache = MailCache(store, job_id, "source", full=False, log=events.append)
        source.open_scope(scope)
        assert source.fetch_state(scope, [1])[1].flags == ("\\Seen",)
        assert conn.flag_fetches == 2
        assert conn.changed_fetches == 0
        assert len(events) == 1
        assert reason in events[0]


def test_imap_source_does_not_cache_state_without_condstore(tmp_path):
    store = db.Store(tmp_path / "source-no-condstore.db")
    job_id = _job(store)
    conn = FakeImap(condstore=False)
    source = ImapSource(Endpoint("imap", host="source.example"), Options())
    source.conn = conn
    source.cache = MailCache(store, job_id, "source", full=False)
    scope = Scope("INBOX", "INBOX")

    source.open_scope(scope)
    states = source.fetch_state(scope, [1])

    assert states[1].flags == ("\\Seen",)
    assert store.get_mail_cache_items(job_id, "source", "INBOX") == {}


def test_imap_source_drops_cached_entries_after_modseq_regression(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    conn = FakeImap(highestmodseq=10)
    source = ImapSource(Endpoint("imap", host="source.example"), Options())
    source.conn = conn
    source.cache = MailCache(store, job_id, "source", full=True)
    scope = Scope("INBOX", "INBOX")
    source.open_scope(scope)
    source.fetch_state(scope, [1])

    conn.highestmodseq = 5
    conn.messages[1]["flags"] = ("\\Flagged",)
    conn.messages[1]["modseq"] = 5
    source.cache = MailCache(store, job_id, "source", full=False)
    source.open_scope(scope)
    assert store.get_mail_cache_items(job_id, "source", "INBOX") == {}

    conn.highestmodseq = 6
    source.cache = MailCache(store, job_id, "source", full=False)
    source.open_scope(scope)
    assert source.fetch_state(scope, [1])[1].flags == ("\\Flagged",)


def test_imap_source_uses_changed_state_and_then_serves_cached_state(tmp_path):
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    conn = FakeImap()
    source = ImapSource(Endpoint("imap", host="source.example"), Options())
    source.conn = conn
    source.cache = MailCache(store, job_id, "source", full=True)
    scope = Scope("INBOX", "INBOX")
    source.open_scope(scope)
    assert source.fetch_state(scope, [1])[1].flags == ("\\Seen",)
    assert conn.flag_fetches == 1
    conn.highestmodseq = 2
    conn.messages[1]["flags"] = ("\\Flagged",)
    conn.messages[1]["modseq"] = 2
    source.cache = MailCache(store, job_id, "source", full=False)
    source.open_scope(scope)
    assert source.fetch_state(scope, [1])[1].flags == ("\\Flagged",)
    assert conn.changed_fetches == 1
    assert conn.flag_fetches == 1


def test_imap_connection_enables_condstore_and_reads_modseq(monkeypatch):
    class Client:
        def __init__(self, *_args, **_kwargs):
            self.enabled = []
            self.fetch_call = None

        def capabilities(self):
            return [b"ENABLE", b"CONDSTORE", b"QRESYNC"]

        def login(self, *_args):
            pass

        def enable(self, *capabilities):
            self.enabled.extend(capabilities)

        def select_folder(self, _name, readonly=True):
            return {b"UIDVALIDITY": 3, b"HIGHESTMODSEQ": b"42"}

        def fetch(self, *args, **kwargs):
            self.fetch_call = (args, kwargs)
            return {1: {b"FLAGS": (b"\\Seen",)}}

        def logout(self):
            pass

    client = Client()
    monkeypatch.setattr(imap, "IMAPClient", lambda *_args, **_kwargs: client)
    connection = imap.ImapConnection(Endpoint("imap", host="mail.example", security="none")).connect()

    assert connection.condstore is True
    assert client.enabled == ["CONDSTORE"]
    assert connection.select("INBOX")["highestmodseq"] == 42
    assert connection.fetch_changed_state(40)[1]["flags"] == ("\\Seen",)
    assert client.fetch_call[0] == ("1:*", [b"FLAGS"])
    assert client.fetch_call[1]["modifiers"] == ["CHANGEDSINCE 40"]
    connection.close()


def test_imap_connection_uses_no_condstore_without_capabilities(monkeypatch):
    class Client:
        def __init__(self, *_args, **_kwargs):
            self.enabled = []

        def capabilities(self):
            return [b"IMAP4REV1"]

        def login(self, *_args):
            pass

        def logout(self):
            pass

    client = Client()
    monkeypatch.setattr(imap, "IMAPClient", lambda *_args, **_kwargs: client)
    connection = imap.ImapConnection(Endpoint("imap", host="mail.example", security="none")).connect()

    assert connection.condstore is False
    assert client.enabled == []
    connection.close()


class FakeJmap:
    def __init__(self):
        self.state = "S0"
        self.items = {
            "one": _jmap_email("one", "one@example.test", "mailbox-old"),
            "gone": _jmap_email("gone", "gone@example.test", "mailbox-old"),
        }
        self.changes = []
        self.full_reads = 0
        self.change_calls = 0

    def email_state(self):
        return self.state

    def iter_email_index(self, page=None, *, on_restart=None):
        self.full_reads += 1
        yield from self.items.values()

    def email_changes(self, state):
        self.change_calls += 1
        result = self.changes.pop(0)
        if isinstance(result, Exception):
            raise result
        assert state in ("S0", "S1")
        return result

    def get_email_index(self, ids):
        return [self.items[item] for item in ids if item in self.items]


def _jmap_email(email_id, key, mailbox_id, keywords=None):
    return {
        "id": email_id,
        "key": key,
        "mailboxIds": {mailbox_id: True},
        "keywords": keywords or {},
    }


def _jmap_dest(store, job_id, client, full, log=None):
    dest = JmapDest(Endpoint("jmap", url="https://dest.example"), Options())
    dest.client = client

    def refresh():
        dest.path_to_id = {"INBOX": "mailbox-old", "Renamed": "mailbox-new"}
        dest.id_to_path = {"mailbox-old": "INBOX", "mailbox-new": "Renamed"}
        dest.role_to_path = {}

    dest.refresh_folders = refresh
    dest.cache = MailCache(store, job_id, "dest", full=full, log=log)
    return dest


def test_jmap_cache_pages_changes_and_refreshes_mailbox_paths(tmp_path, monkeypatch):
    from emailsync.mail import dest as dest_module

    monkeypatch.setattr(dest_module, "key_from_jmap", lambda item: f"mid:{item['key']}")
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    client = FakeJmap()
    _jmap_dest(store, job_id, client, True).index_all(DestIndex())

    client.items = {
        "one": _jmap_email("one", "one@example.test", "mailbox-new", {"$seen": True}),
        "two": _jmap_email("two", "two@example.test", "mailbox-new", {"$flagged": True}),
    }
    client.changes = [
        {
            "created": ["two"],
            "updated": ["one"],
            "destroyed": [],
            "newState": "S1",
            "hasMoreChanges": True,
        },
        {
            "created": [],
            "updated": ["two"],
            "destroyed": ["gone"],
            "newState": "S2",
            "hasMoreChanges": False,
        },
    ]
    index = DestIndex()
    _jmap_dest(store, job_id, client, False).index_all(index)

    assert client.change_calls == 2
    assert client.full_reads == 1
    assert index.count("Renamed", "mid:two@example.test") == 1
    assert index.copies("mid:two@example.test")[0].flags == frozenset({"\\flagged"})
    assert not index.copies("mid:gone@example.test")
    assert store.get_mail_cache_folder(job_id, "dest", "*")["token"] == "S2"


def test_jmap_cache_rebuilds_when_changes_cannot_be_listed(tmp_path, monkeypatch):
    from emailsync.mail import dest as dest_module

    monkeypatch.setattr(dest_module, "key_from_jmap", lambda item: f"mid:{item['key']}")
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    client = FakeJmap()
    _jmap_dest(store, job_id, client, True).index_all(DestIndex())
    client.items["two"] = _jmap_email("two", "two@example.test", "mailbox-new")
    client.changes = [JmapError("cannotCalculateChanges")]
    events = []
    index = DestIndex()
    _jmap_dest(store, job_id, client, False, events.append).index_all(index)

    assert client.full_reads == 2
    assert index.count("Renamed", "mid:two@example.test") == 1
    assert len(events) == 1
    assert "JMAP server couldn't list changes" in events[0]


def test_jmap_cache_drops_ids_missing_from_email_get(tmp_path, monkeypatch):
    from emailsync.mail import dest as dest_module

    monkeypatch.setattr(dest_module, "key_from_jmap", lambda item: f"mid:{item['key']}")
    store = db.Store(tmp_path / "cache.db")
    job_id = _job(store)
    client = FakeJmap()
    _jmap_dest(store, job_id, client, True).index_all(DestIndex())

    del client.items["one"]
    client.changes = [
        {
            "created": [],
            "updated": ["one"],
            "destroyed": [],
            "newState": "S1",
            "hasMoreChanges": False,
        }
    ]
    index = DestIndex()
    _jmap_dest(store, job_id, client, False).index_all(index)

    assert not index.copies("mid:one@example.test")
    assert "one" not in store.get_mail_cache_items(job_id, "dest", "*")


def test_job_edit_and_forget_progress_invalidate_mail_cache(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = db.Store(settings.db_path)
    manager = JobManager(
        store,
        SecretBox.from_settings(settings.secret_key, settings.data_dir),
        settings,
    )
    config = JobConfig(
        "cache invalidation",
        {
            "mail": {
                "source": Endpoint("imap", host="source.example", username="alice", password="source-pass"),
                "dest": Endpoint("imap", host="dest.example", username="alice", password="dest-pass"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(verify=False),
    )
    job_id = manager.create_job(config)
    store.update_job(job_id, status="completed")
    store.ledger_mark(job_id, "mail", "INBOX|1|1", db.DONE, match_key="mid:one")
    store.commit_mail_cache(
        job_id, "source", "INBOX", uidvalidity=1, items=[("1", None, {"flags": ["\\Seen"]})]
    )

    edited = manager._load_config(store.get_job(job_id), resolve=False)
    edited.options.full_check_hours = 12
    manager.edit_job(job_id, edited)

    assert store.get_mail_cache_folder(job_id, "source", "INBOX") is None
    assert len(store.ledger_items(job_id, "mail")) == 1

    store.commit_mail_cache(job_id, "source", "INBOX", uidvalidity=1, items=[("1", None, {"flags": []})])
    manager.forget_progress(job_id)
    assert store.get_mail_cache_folder(job_id, "source", "INBOX") is None
    assert store.ledger_items(job_id, "mail") == []

    store.commit_mail_cache(
        job_id,
        "dest",
        "INBOX",
        uidvalidity=1,
        items=[("1", "mid:one", {"flags": []})],
    )
    store.delete_job(job_id)
    assert store.get_mail_cache_folder(job_id, "dest", "INBOX") is None
    assert store.get_mail_cache_items(job_id, "dest", "INBOX") == {}
