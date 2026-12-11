from emailsync.errors import TransientError
from emailsync.jobs.control import RunControl
from emailsync.jobs.retry import retry_call
from emailsync.mail.dest import ImapDest
from emailsync.mail.fingerprint import summary_from_headers
from emailsync.mail.index import DestIndex
from emailsync.options import Endpoint, Options

HEADER = b"Message-ID: <retry-index@example.test>\r\n"


class FailingSecondBatchConnection:
    def __init__(self, uids):
        self.uids = uids
        self.fetch_calls = 0
        self.reconnects = 0

    def select(self, _name, readonly=True):
        assert readonly
        return {"uidvalidity": 9}

    def search_uids(self):
        return self.uids

    def fetch_meta(self, uids):
        self.fetch_calls += 1
        if self.fetch_calls == 2:
            raise TransientError("temporary fetch failure")
        return {uid: {"header": HEADER, "flags": ()} for uid in uids}

    def reconnect(self):
        self.reconnects += 1


def test_imap_index_retry_does_not_double_count_partial_folder(monkeypatch):
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)
    uids = list(range(1, 1002))
    connection = FailingSecondBatchConnection(uids)
    destination = ImapDest(Endpoint("imap", host="destination"), Options(sync_flags_labels=True))
    destination.conn = connection
    destination._exists = lambda name: name == "INBOX"
    index = DestIndex()
    key = summary_from_headers(HEADER)["key"]

    retry_call(
        lambda: destination.index_folder("INBOX", index),
        RunControl(),
        connection=destination,
    )

    assert connection.fetch_calls == 5
    assert connection.reconnects == 1
    assert index.is_indexed("INBOX")
    assert index.count("INBOX", key) == len(uids)
    refs = index.copies(key)
    assert len(refs) == len(uids)
    assert len({copy.ref for copy in refs}) == len(uids)
