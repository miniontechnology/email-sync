from emailsync import db
from emailsync.mail.cache import MailCache
from emailsync.mail.source import ImapSource, Scope
from emailsync.options import Endpoint, Options


class FakeSourceConnection:
    def __init__(self, count):
        self.condstore = True
        self.uidvalidity = 1
        self.highestmodseq = 10
        self.nomodseq = False
        self.messages = {
            uid: {
                "flags": ("\\Seen",),
                "labels": [],
                "modseq": 10,
            }
            for uid in range(1, count + 1)
        }
        self.selected = None
        self.selected_info = {}
        self.flag_fetches = 0
        self.changed_fetches = 0

    def select(self, name, readonly=True):
        self.selected = name
        self.selected_info = {
            "uidvalidity": self.uidvalidity,
            "highestmodseq": self.highestmodseq,
            "nomodseq": self.nomodseq,
        }
        return self.selected_info

    def ensure_selected(self, name, readonly=True):
        if self.selected != name:
            return self.select(name, readonly)
        return self.selected_info

    def search_uids(self, _since=None):
        return list(self.messages)

    def fetch_changed_state(self, modseq, gmail=False):
        self.changed_fetches += 1
        return {
            uid: {"flags": data["flags"], "labels": data["labels"]}
            for uid, data in self.messages.items()
            if data["modseq"] > modseq
        }

    def fetch_state(self, uids, gmail=False):
        self.flag_fetches += len(uids)
        return {
            uid: {"flags": self.messages[uid]["flags"], "labels": self.messages[uid]["labels"]}
            for uid in uids
            if uid in self.messages
        }


def test_imap_source_loads_cached_items_once_per_scope_and_updates_after_changes(tmp_path, monkeypatch):
    store = db.Store(tmp_path / "source-cache.db")
    job_id = store.create_job("source cache", {}, None)
    connection = FakeSourceConnection(1005)
    source = ImapSource(Endpoint("imap", host="source.example"), Options())
    source.conn = connection
    source.cache = MailCache(store, job_id, "source", full=True)
    scope = Scope("INBOX", "INBOX")
    reads = 0
    get_items = store.get_mail_cache_items

    def counted_items(*args, **kwargs):
        nonlocal reads
        reads += 1
        return get_items(*args, **kwargs)

    monkeypatch.setattr(store, "get_mail_cache_items", counted_items)
    _validity, uids = source.open_scope(scope)
    assert reads == 0

    states = {}
    for start in range(0, len(uids), 200):
        states.update(source.fetch_state(scope, uids[start : start + 200]))
    assert reads == 0
    assert connection.flag_fetches == 1005
    assert len(states) == 1005
    assert states[1].flags == ("\\Seen",)

    connection.highestmodseq = 11
    connection.messages[1]["modseq"] = 11
    connection.messages[1]["flags"] = ("\\Flagged",)
    source.cache = MailCache(store, job_id, "source", full=False)
    source.open_scope(scope)
    assert reads == 1
    assert connection.changed_fetches == 1

    states = {}
    for start in range(0, len(uids), 200):
        states.update(source.fetch_state(scope, uids[start : start + 200]))
    assert reads == 1
    assert connection.flag_fetches == 1005
    assert states[1].flags == ("\\Flagged",)
    assert states[2].flags == ("\\Seen",)


def test_imap_source_keeps_only_current_scope_and_fetches_evicted_scope_from_server(tmp_path):
    store = db.Store(tmp_path / "scope-cache.db")
    job_id = store.create_job("source scope cache", {}, None)
    connection = FakeSourceConnection(2)
    source = ImapSource(Endpoint("imap", host="source.example"), Options())
    source.conn = connection
    source.cache = MailCache(store, job_id, "source", full=True)
    scope_a = Scope("A", "A")
    scope_b = Scope("B", "B")

    source.open_scope(scope_a)
    source.fetch_state(scope_a, [1])
    assert source._cache_items_by_scope["A"]

    source.open_scope(scope_b)
    assert source._cache_items_by_scope == {"B": {}}
    assert source._cache_validated["A"]

    connection.messages[1]["flags"] = ("\\Flagged",)
    flag_fetches = connection.flag_fetches
    state = source.fetch_state(scope_a, [1])

    assert state[1].flags == ("\\Flagged",)
    assert connection.flag_fetches == flag_fetches + 1
    assert source._cache_items_by_scope == {"B": {}}
