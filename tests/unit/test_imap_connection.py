import pytest

from emailsync.connectors.imap import ImapConnection
from emailsync.options import Endpoint

UIDS = list(range(100000, 101700))


class RecordingIMAPClient:
    def __init__(self):
        self.calls = []

    def _record(self, method, uids):
        values = list(uids)
        assert len(values) <= 500
        assert values == sorted(values)
        assert len(",".join(map(str, values))) < 8000
        self.calls.append((method, values))

    def fetch(self, uids, _items):
        self._record("fetch", uids)
        return {
            uid: {
                b"BODY[HEADER.FIELDS (MESSAGE-ID)]": b"Message-ID: <chunked@example.test>\r\n",
                b"FLAGS": (b"\\Seen",),
                b"INTERNALDATE": None,
                b"RFC822.SIZE": 1,
                b"BODY[]": str(uid).encode(),
                b"X-GM-LABELS": (b"Project",),
            }
            for uid in uids
        }

    def add_flags(self, uids, _flags, silent=False):
        assert silent
        self._record("add_flags", uids)

    def remove_flags(self, uids, _flags, silent=False):
        assert silent
        self._record("remove_flags", uids)

    def copy(self, uids, _folder):
        self._record("copy", uids)

    def move(self, uids, _folder):
        self._record("move", uids)

    def add_gmail_labels(self, uids, _labels):
        self._record("add_gmail_labels", uids)

    def remove_gmail_labels(self, uids, _labels):
        self._record("remove_gmail_labels", uids)

    def expunge(self, uids):
        self._record("expunge", uids)


def make_connection():
    connection = ImapConnection(Endpoint("imap", host="imap.example.test"))
    client = RecordingIMAPClient()
    connection.client = client
    return connection, client


def assert_four_sorted_chunks(client, method):
    calls = [(name, batch) for name, batch in client.calls if name == method]
    assert len(calls) == 4
    assert [uid for _name, batch in calls for uid in batch] == UIDS


@pytest.mark.parametrize("method", ["fetch_meta", "fetch_state", "fetch_bodies"])
def test_fetches_are_batched_and_results_are_merged(method):
    connection, client = make_connection()

    result = getattr(connection, method)(UIDS[::-1])

    assert len(result) == len(UIDS)
    assert_four_sorted_chunks(client, "fetch")
    if method == "fetch_meta":
        assert result[UIDS[0]]["header"] == b"Message-ID: <chunked@example.test>\r\n"
    elif method == "fetch_state":
        assert result[UIDS[0]]["flags"] == ("\\Seen",)
    else:
        assert result[UIDS[0]] == str(UIDS[0]).encode()


@pytest.mark.parametrize(
    ("method", "args", "client_method"),
    [
        ("add_flags", (["\\Seen"],), "add_flags"),
        ("remove_flags", (["\\Seen"],), "remove_flags"),
        ("copy", ("Archive",), "copy"),
        ("move", ("Archive",), "move"),
        ("add_gmail_labels", (["Label"],), "add_gmail_labels"),
        ("remove_gmail_labels", (["Label"],), "remove_gmail_labels"),
        ("uid_expunge", (), "expunge"),
    ],
)
def test_uid_mutations_are_batched_in_sorted_chunks(method, args, client_method):
    connection, client = make_connection()

    getattr(connection, method)(UIDS[::-1], *args)

    assert_four_sorted_chunks(client, client_method)


class UnsolicitedFetchIMAPClient(RecordingIMAPClient):
    def fetch(self, uids, items):
        response = super().fetch(uids, items)
        if sum(name == "fetch" for name, _batch in self.calls) == 2:
            response[UIDS[0]] = {b"FLAGS": (b"\\Flagged",)}
        return response


def test_batched_fetch_ignores_extra_uid_without_replacing_existing_data():
    connection = ImapConnection(Endpoint("imap", host="imap.example.test"))
    client = UnsolicitedFetchIMAPClient()
    connection.client = client

    result = connection.fetch_meta(UIDS[:501], gmail=True)

    assert len(result) == 501
    assert result[UIDS[0]]["header"] == b"Message-ID: <chunked@example.test>\r\n"
    assert result[UIDS[0]]["labels"] == ["Project"]
    assert result[UIDS[0]]["flags"] == ("\\Seen",)
