import imaplib

import pytest

from emailsync.connectors import imap as imap_module
from emailsync.connectors.imap import ImapConnection, _append_limit, _login_error_message
from emailsync.errors import PermanentError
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


def test_login_error_message_adds_gmail_app_password_guidance_for_auth_failure():
    endpoint = Endpoint("imap", host="imap.gmail.com", username="kirstenlayman@gmail.com")
    error = RuntimeError(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)")

    message = _login_error_message(endpoint, error)

    assert message.startswith(
        "Login failed for kirstenlayman@gmail.com on imap.gmail.com: "
        "[AUTHENTICATIONFAILED] Invalid credentials (Failure)"
    )
    assert "b'" not in message
    assert message.endswith(
        " Gmail doesn't accept your normal Google password over IMAP. Use an app password "
        "(turn on 2-Step Verification, then create one at https://myaccount.google.com/apppasswords) "
        "or switch the account to Google sign-in. Also check that IMAP is enabled in Gmail settings."
    )


def test_login_error_message_does_not_add_gmail_guidance_for_unrelated_error():
    endpoint = Endpoint("imap", host="imap.googlemail.com", username="user@gmail.com")

    message = _login_error_message(endpoint, ConnectionResetError("connection reset by peer"))

    assert message == "Login failed for user@gmail.com on imap.googlemail.com: connection reset by peer"


def test_login_error_message_does_not_add_gmail_guidance_for_other_hosts():
    endpoint = Endpoint("imap", host="imap.example.test", username="user@example.test")

    message = _login_error_message(endpoint, RuntimeError("AUTHENTICATIONFAILED Invalid credentials"))

    assert (
        message
        == "Login failed for user@example.test on imap.example.test: AUTHENTICATIONFAILED Invalid credentials"
    )


def test_login_error_message_decodes_bytes_and_replaces_invalid_utf8():
    endpoint = Endpoint("imap", host="imap.example.test", username="user@example.test")

    message = _login_error_message(endpoint, RuntimeError(b"  invalid \xff response  "))

    assert message == "Login failed for user@example.test on imap.example.test: invalid \ufffd response"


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


class AppendIMAPClient:
    def __init__(self, error=None):
        self.error = error
        self.append_calls = []

    def append(self, folder, raw, **kwargs):
        self.append_calls.append((folder, raw, kwargs))
        if self.error:
            raise self.error
        return b"[APPENDUID 1 2]"


def test_append_limit_refuses_oversized_message_before_network_call():
    connection = ImapConnection(Endpoint("imap", host="imap.example.test"))
    client = AppendIMAPClient()
    connection.client = client
    connection.append_limit = 1024 * 1024

    with pytest.raises(PermanentError, match="Message is 1.0 MB; the destination accepts at most 1.0 MB"):
        connection.append("INBOX", b"x" * (1024 * 1024 + 1), (), None)

    assert client.append_calls == []


def test_connect_parses_appendlimit_capability(monkeypatch):
    class LoginClient:
        normalise_times = True

        def capabilities(self):
            return [b"IMAP4REV1", b"APPENDLIMIT=4096"]

        def login(self, *_args):
            pass

        def logout(self):
            pass

    client = LoginClient()
    monkeypatch.setattr(imap_module, "IMAPClient", lambda *_args, **_kwargs: client)
    connection = ImapConnection(Endpoint("imap", host="imap.example.test"))

    assert connection.connect().append_limit == 4096
    connection.close()


def test_bare_appendlimit_has_no_global_limit():
    assert _append_limit({"APPENDLIMIT=1234"}) == 1234
    assert _append_limit({"APPENDLIMIT"}) is None
    connection = ImapConnection(Endpoint("imap", host="imap.example.test"))
    client = AppendIMAPClient()
    connection.client = client
    connection.append_limit = _append_limit({"APPENDLIMIT"})

    connection.append("INBOX", b"x" * (1024 * 1024 + 1), (), None)

    assert len(client.append_calls) == 1


def test_append_toobig_reply_includes_message_size():
    connection = ImapConnection(Endpoint("imap", host="imap.example.test"))
    client = AppendIMAPClient(imaplib.IMAP4.error("[TOOBIG] Message too large"))
    connection.client = client
    raw = b"x" * (2 * 1024 * 1024)

    with pytest.raises(PermanentError) as error:
        connection.append("INBOX", raw, (), None)

    assert "2.0 MB" in str(error.value)
    assert "[TOOBIG] Message too large" in str(error.value)
