import datetime as dt
import logging
import threading
from types import SimpleNamespace

import pytest
from exchangelib.errors import (
    ErrorAccessDenied,
    ErrorImpersonateUserDenied,
    ErrorItemNotFound,
    ErrorNonExistentMailbox,
    ErrorServerBusy,
    ErrorTimeoutExpired,
    TransportError,
    UnauthorizedError,
)
from requests import ConnectionError as RequestsConnectionError
from requests import Timeout as RequestsTimeout
from requests.adapters import HTTPAdapter

from emailsync.connectors import ews
from emailsync.errors import AuthError, PermanentError, ThrottledError, TransientError
from emailsync.mail.ews_source import EwsSource
from emailsync.mail.fingerprint import addresses, match_key, normalize_message_id
from emailsync.mail.source import Scope
from emailsync.options import Endpoint, JobConfig, Options


class FakeQuery:
    def __init__(self, items):
        self.items = items
        self.fields = ()
        self.page_size = None

    def only(self, *fields):
        self.fields = fields
        return self

    def __iter__(self):
        return iter(self.items)


class FakeFolder:
    def __init__(self, folder_id, name, *, parent_id="root", folder_class="IPF.Note", items=()):
        self.id = folder_id
        self.name = name
        self.parent_folder_id = SimpleNamespace(id=parent_id) if parent_id else None
        self.folder_class = folder_class
        self.items = list(items)
        self.query = FakeQuery(self.items)

    def all(self):
        return self.query


class FakeRoot:
    def __init__(self, folders):
        self.id = "root"
        self.folders = folders

    def walk(self):
        return self.folders


def _account(folders):
    roles = {
        "inbox": "inbox",
        "sent": "sent",
        "trash": "trash",
        "junk": "junk",
        "drafts": "drafts",
        "archive": "archive",
    }
    account = SimpleNamespace(msg_folder_root=FakeRoot(folders))
    for folder_id, attribute in roles.items():
        setattr(account, attribute, next((f for f in folders if f.id == folder_id), None))
    return account


def _message(item_id, *, received=None, **overrides):
    values = {
        "id": item_id,
        "changekey": f"ck-{item_id}",
        "mime_content": b"message",
        "is_read": False,
        "is_draft": False,
        "ews_flag_status": None,
        "datetime_received": received or dt.datetime(2024, 1, 2, tzinfo=dt.UTC),
        "datetime_sent": dt.datetime(2024, 1, 2, 12, tzinfo=dt.UTC),
        "size": 7,
        "subject": "Subject",
        "message_id": f"<{item_id}@example.test>",
        "author": SimpleNamespace(email_address="sender@example.test"),
        "sender": None,
        "to_recipients": [SimpleNamespace(email_address="recipient@example.test")],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeEwsProtocol:
    def __init__(self, service_endpoint, credentials, auth_type):
        self.service_endpoint = service_endpoint
        self.credentials = credentials
        self.auth_type = auth_type
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class FakeEwsProtocolCache:
    def __init__(self):
        self._protocol_cache = {}
        self._protocol_cache_lock = threading.Lock()

    @staticmethod
    def _cache_key(config):
        return config.service_endpoint, config.credentials

    def __getitem__(self, config):
        return self._protocol_cache[self._cache_key(config)]

    def __delitem__(self, config):
        del self._protocol_cache[self._cache_key(config)]


def _mock_ews_account_components(monkeypatch, *, fail_account=False):
    cache = FakeEwsProtocolCache()

    class FakeCredentials:
        def __init__(self, username, password):
            self.username = username
            self.password = password

        def __hash__(self):
            return hash((self.username, self.password))

        def __eq__(self, other):
            return isinstance(other, FakeCredentials) and (
                self.username,
                self.password,
            ) == (other.username, other.password)

    class FakeAccount:
        def __init__(self, config, **_kwargs):
            if fail_account:
                raise RuntimeError("account construction failed")
            cache_key = cache._cache_key(config)
            with cache._protocol_cache_lock:
                try:
                    protocol, _cached_at = cache._protocol_cache[cache_key]
                except KeyError:
                    protocol = FakeEwsProtocol(config.service_endpoint, config.credentials, config.auth_type)
                    cache._protocol_cache[cache_key] = protocol, None
            self.protocol = protocol

    monkeypatch.setattr(ews, "Protocol", cache)
    monkeypatch.setattr(ews, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(ews, "Credentials", FakeCredentials)
    monkeypatch.setattr(ews, "FailFast", lambda: "fail-fast")
    monkeypatch.setattr(ews, "Account", FakeAccount)
    monkeypatch.setattr(ews, "_ews_protocol_refcounts", {})
    return cache


def test_ews_folders_filter_non_mail_and_map_special_roles_and_paths():
    folders = [
        FakeFolder("inbox", "Inbox"),
        FakeFolder("sent", "Sent Items"),
        FakeFolder("trash", "Deleted Items"),
        FakeFolder("junk", "Junk Email"),
        FakeFolder("drafts", "Drafts"),
        FakeFolder("archive", "Online Archive"),
        FakeFolder("nested", "Sub/Folder", parent_id="inbox", folder_class=None),
        FakeFolder("contacts", "Contacts", folder_class="IPF.Contact"),
    ]
    source = EwsSource(Endpoint("ews"), Options())
    source.account = _account(folders)

    result = source.folders()
    by_name = {folder.name: folder for folder in result}

    assert set(by_name) == {
        "INBOX",
        "Sent Items",
        "Deleted Items",
        "Junk Email",
        "Drafts",
        "Online Archive",
        "INBOX/Sub_Folder",
    }
    assert by_name["INBOX"].role == "inbox"
    assert by_name["Sent Items"].flags == ("\\Sent",)
    assert by_name["Deleted Items"].role == "trash"
    assert by_name["Junk Email"].role == "junk"
    assert by_name["Drafts"].flags == ("\\Drafts",)
    assert by_name["Online Archive"].flags == ("\\Archive",)


def test_ews_sources_release_shared_protocol_after_last_close(monkeypatch):
    cache = _mock_ews_account_components(monkeypatch)
    endpoint = Endpoint(
        "ews",
        url="https://mail.example.test/EWS/Exchange.asmx",
        username="alice@example.test",
        password="password",
        ews_auth="basic",
    )
    first = EwsSource(endpoint, Options())
    second = EwsSource(endpoint, Options())

    first.connect()
    second.connect()

    account = second.account
    protocol = first.account.protocol
    cache_key = cache._cache_key(first.account.protocol)

    assert second.account.protocol is protocol
    assert ews._ews_protocol_refcounts[cache_key] == 2

    first._folders_by_name["INBOX"] = object()
    first._listed_by_scope["INBOX"] = object()
    first.close()
    first.close()

    assert first.account is None
    assert first._folders_by_name == {}
    assert first._listed_by_scope == {}
    assert protocol.close_calls == 0
    assert cache_key in cache._protocol_cache
    assert ews._ews_protocol_refcounts[cache_key] == 1

    second.close()
    ews.release_ews_account(account)
    second.close()

    assert protocol.close_calls == 1
    assert cache_key not in cache._protocol_cache
    assert cache_key not in ews._ews_protocol_refcounts


def test_ews_failed_account_creation_does_not_increment_protocol_users(monkeypatch):
    _mock_ews_account_components(monkeypatch, fail_account=True)
    source = EwsSource(
        Endpoint(
            "ews",
            url="https://mail.example.test/EWS/Exchange.asmx",
            username="alice@example.test",
            password="password",
            ews_auth="basic",
        ),
        Options(),
    )

    with pytest.raises(RuntimeError, match="account construction failed"):
        source.connect()

    assert source.account is None
    assert ews._ews_protocol_refcounts == {}
    source.close()


def test_failed_reserved_account_evicts_protocol_after_last_release(monkeypatch):
    cache = _mock_ews_account_components(monkeypatch)
    endpoint = Endpoint(
        "ews",
        url="https://mail.example.test/EWS/Exchange.asmx",
        username="alice@example.test",
        password="password",
        ews_auth="basic",
    )
    account_a = ews.make_ews_account(endpoint)
    protocol = account_a.protocol
    cache_key = cache._cache_key(protocol)
    constructor_started = threading.Event()
    unblock_constructor = threading.Event()
    account_errors = []

    def blocked_failing_account(**_kwargs):
        constructor_started.set()
        if not unblock_constructor.wait(timeout=5):
            raise TimeoutError("account constructor remained blocked")
        raise RuntimeError("account construction failed")

    monkeypatch.setattr(ews, "Account", blocked_failing_account)

    def create_account_b():
        try:
            ews.make_ews_account(endpoint)
        except Exception as error:
            account_errors.append(error)

    creation_thread = threading.Thread(target=create_account_b, daemon=True)
    creation_thread.start()
    try:
        assert constructor_started.wait(timeout=2), account_errors
        assert ews._ews_protocol_refcounts[cache_key] == 2

        ews.release_ews_account(account_a)

        assert ews._ews_protocol_refcounts[cache_key] == 1
        assert protocol.close_calls == 0
        assert cache_key in cache._protocol_cache
    finally:
        unblock_constructor.set()
        creation_thread.join(timeout=5)
        ews.release_ews_account(account_a)

    assert not creation_thread.is_alive()
    assert len(account_errors) == 1
    assert isinstance(account_errors[0], RuntimeError)
    assert str(account_errors[0]) == "account construction failed"
    assert cache_key not in ews._ews_protocol_refcounts
    assert cache_key not in cache._protocol_cache
    assert protocol.close_calls == 1


def test_blocked_account_creation_does_not_block_other_protocol_release(monkeypatch):
    _mock_ews_account_components(monkeypatch)
    existing_endpoint = Endpoint(
        "ews",
        url="https://existing.example.test/EWS/Exchange.asmx",
        username="existing@example.test",
        password="password",
        ews_auth="basic",
    )
    existing_account = ews.make_ews_account(existing_endpoint)
    blocked_endpoint = Endpoint(
        "ews",
        url="https://blocked.example.test/EWS/Exchange.asmx",
        username="blocked@example.test",
        password="password",
        ews_auth="basic",
    )
    real_account = ews.Account
    constructor_started = threading.Event()
    unblock_constructor = threading.Event()
    release_completed = threading.Event()
    created_accounts = []
    thread_errors = []

    def blocked_account(config, **kwargs):
        if config.service_endpoint == blocked_endpoint.url:
            constructor_started.set()
            if not unblock_constructor.wait(timeout=5):
                raise TimeoutError("account constructor remained blocked")
        return real_account(config, **kwargs)

    monkeypatch.setattr(ews, "Account", blocked_account)

    def create_account():
        try:
            created_accounts.append(ews.make_ews_account(blocked_endpoint))
        except Exception as error:
            thread_errors.append(error)

    def release_existing_account():
        try:
            ews.release_ews_account(existing_account)
        except Exception as error:
            thread_errors.append(error)
        finally:
            release_completed.set()

    creation_thread = threading.Thread(target=create_account, daemon=True)
    release_thread = None
    creation_thread.start()
    try:
        assert constructor_started.wait(timeout=2)
        release_thread = threading.Thread(target=release_existing_account, daemon=True)
        release_thread.start()
        assert release_completed.wait(timeout=2)
    finally:
        unblock_constructor.set()
        creation_thread.join(timeout=5)
        if release_thread is not None:
            release_thread.join(timeout=5)
        ews.release_ews_account(existing_account)
        for account in created_accounts:
            ews.release_ews_account(account)

    assert not creation_thread.is_alive()
    assert release_thread is not None and not release_thread.is_alive()
    assert not thread_errors
    assert len(created_accounts) == 1


def test_ews_scope_metadata_flags_key_and_stable_ids():
    received = dt.datetime(2024, 1, 2, 13, tzinfo=dt.UTC)
    item = _message(
        "item-1",
        received=received,
        is_read=True,
        is_draft=True,
        ews_flag_status=2,
        message_id=None,
    )
    inbox = FakeFolder("inbox", "Inbox", items=[item, SimpleNamespace(id="non-message")])
    source = EwsSource(Endpoint("ews"), Options())
    source.account = _account([inbox])
    scope = Scope("INBOX", "@inbox")
    source.folders()

    validity, uids = source.open_scope(scope)
    meta = source.fetch_meta(scope, uids)[uids[0]]
    second_validity, second_uids = source.open_scope(scope)

    assert validity == second_validity
    assert uids == second_uids
    assert validity > 0
    assert uids[0] > 0
    assert meta.key == match_key(
        normalize_message_id(None),
        int(item.datetime_sent.timestamp()),
        addresses("sender@example.test"),
        addresses("recipient@example.test"),
        "Subject",
    )
    assert meta.flags == ("\\Seen", "\\Flagged", "\\Draft")
    assert meta.targets == ["@inbox"]
    assert meta.internaldate == received
    assert meta.size == 7
    assert source.fetch_state(scope, uids)[uids[0]].flags == meta.flags
    assert inbox.query.page_size == 500
    assert {
        "id",
        "changekey",
        "is_read",
        "is_draft",
        "ews_flag_status",
        "datetime_received",
        "datetime_sent",
        "size",
        "subject",
        "message_id",
        "author",
        "sender",
        "to_recipients",
    }.issubset(inbox.query.fields)


def test_ews_open_scope_logs_per_item_listing_errors_and_continues(caplog):
    inbox = FakeFolder("inbox", "Inbox", items=[_message("good"), RuntimeError("corrupt item")])
    source = EwsSource(Endpoint("ews"), Options())
    source.account = _account([inbox])
    logs = []
    source.on_log = lambda message, level: logs.append((message, level))
    scope = Scope("INBOX", "@inbox")
    source.folders()

    _validity, uids = source.open_scope(scope)

    assert len(uids) == 1
    assert logs == [("Skipped 1 EWS items in folder INBOX: corrupt item", "warning")]

    source.on_log = None
    with caplog.at_level(logging.WARNING, logger="emailsync.mail.ews_source"):
        source.open_scope(scope)

    assert "Skipped 1 EWS items in folder INBOX: corrupt item" in caplog.text


def test_ews_source_since_filter_uses_received_date():
    inbox = FakeFolder(
        "inbox",
        "Inbox",
        items=[
            _message("old", received=dt.datetime(2024, 1, 31, tzinfo=dt.UTC)),
            _message("new", received=dt.datetime(2024, 2, 1, tzinfo=dt.UTC)),
        ],
    )
    source = EwsSource(Endpoint("ews"), Options(since="2024-02-01"))
    source.account = _account([inbox])
    scope = Scope("INBOX", "@inbox")
    source.folders()

    _validity, uids = source.open_scope(scope)

    assert len(uids) == 1
    assert source.fetch_meta(scope, uids)[uids[0]].key == "mid:new@example.test"


def test_ews_fetch_bodies_batches_by_fifty_and_omits_vanished_items():
    inbox = FakeFolder("inbox", "Inbox", items=[_message(str(index)) for index in range(101)])
    account = _account([inbox])
    calls = []

    def fetch(*, ids, only_fields):
        calls.append((list(ids), only_fields))
        return [
            SimpleNamespace(id=item_id, mime_content=item_id.encode())
            for item_id, _changekey in ids
            if item_id != "53"
        ]

    account.fetch = fetch
    source = EwsSource(Endpoint("ews"), Options())
    source.account = account
    scope = Scope("INBOX", "@inbox")
    source.folders()
    _validity, uids = source.open_scope(scope)

    bodies = source.fetch_bodies(scope, uids)

    assert [len(ids) for ids, _fields in calls] == [50, 50, 1]
    assert all(fields == ["mime_content"] for _ids, fields in calls)
    assert len(bodies) == 100
    assert "53" not in {body.decode() for body in bodies.values()}


def test_ews_fetch_bodies_uses_scope_ids_across_source_instances():
    item = _message("item-1")
    inbox = FakeFolder("inbox", "Inbox", items=[item])
    coordinator = EwsSource(Endpoint("ews"), Options())
    coordinator.account = _account([inbox])
    coordinator.folders()
    scope = Scope("INBOX", "@inbox")
    _validity, uids = coordinator.open_scope(scope)

    worker = EwsSource(Endpoint("ews"), Options())
    worker.account = SimpleNamespace(fetch=lambda *, ids, only_fields: [item for _item_id, _changekey in ids])

    assert worker.fetch_bodies(scope, uids) == {uids[0]: b"message"}


def test_ews_fetch_recovers_nonvanished_items_from_item_not_found_batch():
    inbox = FakeFolder("inbox", "Inbox", items=[_message("present"), _message("gone")])
    account = _account([inbox])
    calls = []

    def fetch(*, ids, only_fields):
        calls.append(ids)
        if len(ids) > 1:
            raise ErrorItemNotFound("one item vanished")
        item_id, _changekey = ids[0]
        if item_id == "gone":
            raise ErrorItemNotFound("gone")
        return [SimpleNamespace(id=item_id, mime_content=b"present")]

    account.fetch = fetch
    source = EwsSource(Endpoint("ews"), Options())
    source.account = account
    scope = Scope("INBOX", "@inbox")
    source.folders()
    _validity, uids = source.open_scope(scope)

    bodies = source.fetch_bodies(scope, uids)

    assert len(calls) == 3
    assert list(bodies.values()) == [b"present"]


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (UnauthorizedError("no"), AuthError, "authentication failed"),
        (ErrorAccessDenied("no"), AuthError, "access was denied"),
        (ErrorNonExistentMailbox("no"), PermanentError, "mailbox does not exist"),
        (
            ErrorImpersonateUserDenied("no"),
            AuthError,
            "ApplicationImpersonation",
        ),
        (ErrorServerBusy("no"), ThrottledError, "Exchange server busy"),
        (ErrorTimeoutExpired("no"), TransientError, "Temporary EWS"),
        (TransportError("no"), TransientError, "Temporary EWS"),
        (RequestsConnectionError("no"), TransientError, "Temporary EWS"),
        (RequestsTimeout("no"), TransientError, "Temporary EWS"),
    ],
)
def test_ews_errors_are_mapped(error, expected, message):
    with pytest.raises(expected, match=message):
        ews.call_ews(lambda: (_ for _ in ()).throw(error))


@pytest.mark.parametrize(("back_off", "expected"), [(12, 12), (None, None), (0, None), (-1, None)])
def test_ews_server_busy_uses_server_backoff(back_off, expected):
    error = ErrorServerBusy("busy", back_off=back_off) if back_off is not None else ErrorServerBusy("busy")
    with pytest.raises(ThrottledError) as caught:
        ews.call_ews(lambda: (_ for _ in ()).throw(error))
    assert caught.value.retry_after == expected


def test_make_ews_account_uses_login_username_auth_type_and_optional_access_type(monkeypatch):
    monkeypatch.setattr(ews, "_ews_protocol_refcounts", {})
    captured = {}

    class FakeAccount:
        def __init__(self, **kwargs):
            captured["account"] = kwargs

    class FakeConfiguration:
        def __init__(self, **kwargs):
            self.values = kwargs
            self.service_endpoint = kwargs["service_endpoint"]
            self.credentials = kwargs["credentials"]
            captured["configuration"] = self

    class EmptyProtocolCache:
        _protocol_cache_lock = threading.Lock()

        def __getitem__(self, _config):
            raise KeyError

    class FakeCredentials:
        def __init__(self, **kwargs):
            self.values = kwargs
            captured["credentials"] = self

    monkeypatch.setattr(ews, "Account", FakeAccount)
    monkeypatch.setattr(ews, "Configuration", FakeConfiguration)
    monkeypatch.setattr(ews, "Credentials", FakeCredentials)
    monkeypatch.setattr(ews, "FailFast", lambda: "fail-fast")
    monkeypatch.setattr(ews, "Protocol", EmptyProtocolCache())
    endpoint = Endpoint(
        "ews",
        url="https://mail.example.test/EWS/Exchange.asmx",
        username="alice@example.test",
        password="password",
        ews_auth="basic",
    )
    endpoint.login_username = "alice%admin"

    ews.make_ews_account(endpoint)

    assert captured["configuration"].values == {
        "service_endpoint": endpoint.url,
        "credentials": captured["credentials"],
        "auth_type": ews.BASIC,
        "retry_policy": "fail-fast",
    }
    assert captured["credentials"].values == {
        "username": "alice%admin",
        "password": "password",
    }
    assert captured["account"] == {
        "primary_smtp_address": "alice@example.test",
        "config": captured["configuration"],
        "autodiscover": False,
        "access_type": ews.DELEGATE,
    }
    assert ews.BaseProtocol.HTTP_ADAPTER_CLS is ews._EwsHTTPAdapter
    endpoint.ews_auth = "ntlm"
    ews.make_ews_account(endpoint)
    assert captured["configuration"].values["auth_type"] == ews.NTLM
    endpoint.ews_auth = "basic"
    endpoint.ews_access_type = "impersonation"
    endpoint.act_as = "bob@example.test"
    ews.make_ews_account(endpoint)
    assert captured["account"]["primary_smtp_address"] == "bob@example.test"
    assert captured["account"]["access_type"] == ews.IMPERSONATION
    endpoint.ews_access_type = "delegate"
    ews.make_ews_account(endpoint)
    assert captured["account"]["access_type"] == ews.DELEGATE
    endpoint.insecure_tls = True
    ews.make_ews_account(endpoint)
    with ews._insecure_origins_lock:
        assert ews._origin(endpoint.url) in ews._insecure_origins
    endpoint.insecure_tls = False
    ews.make_ews_account(endpoint)
    with ews._insecure_origins_lock:
        assert ews._origin(endpoint.url) not in ews._insecure_origins


def test_ews_http_adapter_disables_verification_only_for_insecure_origin(monkeypatch):
    sent = []

    def fake_send(_adapter, request, **kwargs):
        sent.append((request.url, kwargs["verify"]))
        return None

    monkeypatch.setattr(HTTPAdapter, "send", fake_send)
    origin = ews._origin("https://mail.example.test/EWS/Exchange.asmx")
    ews._set_insecure_origin(origin, True)
    adapter = ews._EwsHTTPAdapter()
    try:
        adapter.send(SimpleNamespace(url="https://mail.example.test/path"), verify=True)
        adapter.send(SimpleNamespace(url="https://mail.example.test:443/path"), verify=True)
        adapter.send(SimpleNamespace(url="http://mail.example.test/path"), verify=True)
    finally:
        ews._set_insecure_origin(origin, False)

    assert sent == [
        ("https://mail.example.test/path", False),
        ("https://mail.example.test:443/path", False),
        ("http://mail.example.test/path", True),
    ]


def test_ews_job_validation_rejects_two_way_mail():
    config = JobConfig(
        "EWS migration",
        {
            "mail": {
                "source": Endpoint(
                    "ews",
                    url="https://mail.example.test/EWS/Exchange.asmx",
                    username="alice@example.test",
                ),
                "dest": Endpoint("imap", host="imap.example.test", username="alice"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )

    assert config.validate() == []
    config.options.two_way = True
    config.options.sync_interval_minutes = 15
    assert any("IMAP or Gmail mail source" in error for error in config.validate())


@pytest.mark.parametrize(
    ("cached_type", "should_delete"),
    [
        ("exception", True),
        (ews.NTLM, True),
        (ews.BASIC, False),
    ],
)
def test_make_ews_account_invalidates_cached_protocol_with_stale_auth_type(
    monkeypatch, cached_type, should_delete
):
    monkeypatch.setattr(ews, "_ews_protocol_refcounts", {})

    class FakeProtocolCache:
        def __init__(self, cached):
            self.cached = cached
            self.deleted = []
            self._protocol_cache_lock = threading.Lock()

        def __getitem__(self, config):
            return self.cached, None

        def __delitem__(self, config):
            self.deleted.append(config)

    cached = (
        RuntimeError("cached protocol failure")
        if cached_type == "exception"
        else SimpleNamespace(auth_type=cached_type)
    )
    cache = FakeProtocolCache(cached)
    monkeypatch.setattr(ews, "Protocol", cache)
    monkeypatch.setattr(ews, "Account", lambda **kwargs: kwargs)
    endpoint = Endpoint(
        "ews",
        url="https://mail.example.test/EWS/Exchange.asmx",
        username="alice@example.test",
        password="password",
        ews_auth="basic",
    )

    result = ews.make_ews_account(endpoint)

    assert bool(cache.deleted) is should_delete
    assert result["config"].auth_type == ews.BASIC


def test_make_ews_account_handles_cached_protocol_deleted_concurrently(monkeypatch):
    monkeypatch.setattr(ews, "_ews_protocol_refcounts", {}, raising=False)

    class FakeProtocolCache:
        _protocol_cache_lock = threading.Lock()

        def __init__(self):
            self.delete_calls = 0

        def __getitem__(self, _config):
            assert self._protocol_cache_lock.locked()
            return SimpleNamespace(auth_type=ews.NTLM), None

        def __delitem__(self, _config):
            assert self._protocol_cache_lock.locked()
            self.delete_calls += 1
            raise KeyError

    cache = FakeProtocolCache()
    monkeypatch.setattr(ews, "Protocol", cache)
    monkeypatch.setattr(ews, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(ews, "Credentials", lambda **kwargs: object())
    monkeypatch.setattr(ews, "FailFast", lambda: "fail-fast")
    monkeypatch.setattr(ews, "Account", lambda **kwargs: kwargs)
    endpoint = Endpoint(
        "ews",
        url="https://mail.example.test/EWS/Exchange.asmx",
        username="alice@example.test",
        password="password",
        ews_auth="basic",
    )

    ews.make_ews_account(endpoint)
    ews.make_ews_account(endpoint)

    assert cache.delete_calls == 2
