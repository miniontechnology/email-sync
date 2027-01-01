import pytest

from emailsync import db
from emailsync.config import Settings
from emailsync.connectors.dav import DavClient
from emailsync.connectors.imap import ImapConnection
from emailsync.connectors.jmap import JmapClient
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.errors import AuthError
from emailsync.jobs.manager import JobManager, ResetConfirmationRequired, _identity
from emailsync.options import Endpoint, JobConfig, Options


class FakeImapClient:
    capabilities_list = []
    failure = None

    def __init__(self, *_args, **_kwargs):
        self.normalise_times = True
        self.shutdown_called = False
        self.login_args = None
        self.plain_login_args = None
        type(self).last = self

    def capabilities(self):
        return self.capabilities_list

    def login(self, *args):
        self.login_args = args
        if self.failure:
            raise self.failure

    def plain_login(self, *args, **kwargs):
        self.plain_login_args = (args, kwargs)

    def shutdown(self):
        self.shutdown_called = True


def test_imap_uses_authzid_with_sasl_plain(monkeypatch):
    FakeImapClient.capabilities_list = ["AUTH=PLAIN"]
    FakeImapClient.login_args = None
    FakeImapClient.plain_login_args = None
    FakeImapClient.failure = None
    monkeypatch.setattr("emailsync.connectors.imap.IMAPClient", FakeImapClient)
    endpoint = Endpoint(
        "imap", host="imap.example.test", username="target@example.test", password="admin-secret"
    )
    endpoint.login_username = "admin@example.test"
    endpoint.authzid = "target@example.test"

    ImapConnection(endpoint).connect()

    assert FakeImapClient.last.plain_login_args == (
        ("admin@example.test", "admin-secret"),
        {"authorization_identity": "target@example.test"},
    )
    assert FakeImapClient.last.login_args is None


def test_imap_uses_stalwart_impersonation_login_username(monkeypatch):
    FakeImapClient.capabilities_list = []
    FakeImapClient.login_args = None
    FakeImapClient.plain_login_args = None
    FakeImapClient.failure = None
    monkeypatch.setattr("emailsync.connectors.imap.IMAPClient", FakeImapClient)
    endpoint = Endpoint("imap", host="imap.example.test", username="target@example.test", password="secret")
    endpoint.login_username = "target@example.test%admin@example.test"

    ImapConnection(endpoint).connect()

    assert FakeImapClient.last.login_args == ("target@example.test%admin@example.test", "secret")


def test_imap_authzid_requires_plain_and_password_errors_keep_server_reason(monkeypatch):
    FakeImapClient.capabilities_list = []
    FakeImapClient.login_args = None
    FakeImapClient.plain_login_args = None
    FakeImapClient.failure = None
    monkeypatch.setattr("emailsync.connectors.imap.IMAPClient", FakeImapClient)
    endpoint = Endpoint("imap", host="imap.example.test", username="target", password="secret")
    endpoint.login_username = "admin"
    endpoint.authzid = "target"

    with pytest.raises(AuthError, match="server doesn't support SASL PLAIN"):
        ImapConnection(endpoint).connect()

    endpoint.authzid = ""
    FakeImapClient.failure = RuntimeError("AUTHENTICATIONFAILED")
    with pytest.raises(AuthError) as error:
        ImapConnection(endpoint).connect()
    assert str(error.value) == "Login failed for admin on imap.example.test: AUTHENTICATIONFAILED"
    assert "secret" not in str(error.value)


def test_jmap_basic_auth_uses_login_username(monkeypatch):
    captured = {}

    class FakeHttp:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("emailsync.connectors.jmap.httpx.Client", FakeHttp)
    endpoint = Endpoint("jmap", url="https://mail.example.test", username="target", password="secret")
    endpoint.login_username = "target*admin"

    JmapClient(endpoint)

    assert captured["auth"] == ("target*admin", "secret")


def test_dav_basic_auth_uses_login_username(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        headers = {}

    class FakeHttp:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def request(self, *_args, **kwargs):
            captured.update(kwargs)
            return FakeResponse()

        def close(self):
            pass

    monkeypatch.setattr("emailsync.connectors.dav.httpx.Client", FakeHttp)
    endpoint = Endpoint("carddav", url="https://mail.example.test", username="target", password="secret")
    endpoint.login_username = "target%admin"

    client = DavClient(endpoint)
    client._request("GET", endpoint.url)
    client.close()

    assert captured["auth"] == ("target%admin", "secret")


def admin_job_config(account_id):
    return JobConfig(
        "Admin migration",
        {
            "mail": {
                "source": Endpoint("imap", account_id=account_id, act_as="source@example.test"),
                "dest": Endpoint("imap", account_id=account_id, act_as="dest@example.test"),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )


def test_act_as_changes_job_identity_and_triggers_existing_reset_path(tmp_path):
    source = Endpoint("imap", account_id=1, act_as="Source@example.test")
    changed_case = Endpoint("imap", account_id=1, act_as="source@example.test")
    changed_mailbox = Endpoint("imap", account_id=1, act_as="other@example.test")
    assert _identity(source) == _identity(changed_case)
    assert _identity(source) != _identity(changed_mailbox)

    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    account_id = store.create_account(
        "Admin",
        {
            "type": "imap",
            "host": "imap.example.test",
            "username": "admin@example.test",
            "auth_method": "password",
            "admin_mode": "stalwart",
        },
        secretbox.encrypt({"password": "secret"}),
    )
    manager = JobManager(store, secretbox, settings)
    job_id = manager.create_job(admin_job_config(account_id))
    store.update_job(job_id, status="completed")
    store.ledger_mark(job_id, "mail", "message-1", db.DONE)
    edited = manager._load_config(store.get_job(job_id), resolve=False)
    edited.endpoints["mail"]["source"].act_as = "other@example.test"

    with pytest.raises(ResetConfirmationRequired, match="mail"):
        manager.edit_job(job_id, edited)

    assert manager.edit_job(job_id, edited, confirm_reset=True) == ["mail"]
    assert store.ledger_counts(job_id, "mail") == {}
