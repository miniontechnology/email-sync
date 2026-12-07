from emailsync import db
from emailsync.config import Settings
from emailsync.crypto import SecretBox
from emailsync.jobs.control import RunControl
from emailsync.jobs.manager import JobManager
from emailsync.mail.cache import MailCache
from emailsync.mail.dest import ImapDest
from emailsync.mail.folders import Folder
from emailsync.mail.index import DestIndex
from emailsync.mail.pipeline import MailMigration
from emailsync.options import Endpoint, JobConfig, Options


class FakeDestination:
    def __init__(self):
        self.condstore = True
        self.uidvalidity = 1
        self.highestmodseq = 1
        self.nomodseq = False
        self.messages = {
            1: {
                "header": (
                    b"Message-ID: <one@example.test>\r\n"
                    b"Date: Tue, 01 Jan 2019 12:00:00 +0000\r\n"
                    b"Subject: one\r\n\r\n"
                ),
                "flags": (),
                "labels": [],
            }
        }
        self.header_fetches = 0
        self.selected_info = {}

    def select(self, _name, readonly=True):
        self.selected_info = {
            "uidvalidity": self.uidvalidity,
            "highestmodseq": self.highestmodseq,
            "nomodseq": self.nomodseq,
            "permanentflags": set(),
        }
        return self.selected_info

    def search_uids(self, _since=None):
        return list(self.messages)

    def fetch_meta(self, uids, gmail=False):
        self.header_fetches += len(uids)
        return {
            uid: {
                **self.messages[uid],
                "internaldate": None,
                "size": len(self.messages[uid]["header"]),
                "gm_msgid": None,
            }
            for uid in uids
        }

    def fetch_changed_state(self, _modseq):
        return {}


def _saved_account(store, secretbox, name, host, username, password):
    account_id = store.create_account(
        name,
        {
            "type": "imap",
            "host": host,
            "port": 993,
            "security": "ssl",
            "username": username,
            "auth_method": "password",
        },
        secretbox.encrypt({"password": password}),
    )
    return account_id


def _setup_job(tmp_path):
    settings = Settings(tmp_path, "test-key", 2, True, "INFO")
    store = db.Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    manager = JobManager(store, secretbox, settings)
    source_id = _saved_account(store, secretbox, "Source", "source.example", "source-user", "source-pass")
    dest_id = _saved_account(store, secretbox, "Destination", "dest.example", "dest-user", "dest-pass")
    config = JobConfig(
        "Cache identity",
        {
            "mail": {
                "source": Endpoint("imap", account_id=source_id),
                "dest": Endpoint("imap", account_id=dest_id),
            },
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        Options(),
    )
    job_id = manager.create_job(config)
    return store, secretbox, manager, job_id, dest_id


def _migration(store, manager, job_id):
    config = manager._load_config(store.get_job(job_id))
    return MailMigration(store, job_id, config, RunControl())


def _index_destination(store, job_id, endpoint, connection):
    dest = ImapDest(endpoint, Options())
    dest.conn = connection
    dest.folders = {"INBOX": Folder("INBOX")}
    dest.cache = MailCache(store, job_id, "dest", full=False)
    dest.index_folder("INBOX", DestIndex())


def test_saved_account_host_or_username_edits_clear_mail_cache(tmp_path):
    for field, value in (("host", "new-dest.example"), ("username", "new-dest-user")):
        case = tmp_path / field
        case.mkdir()
        store, _secretbox, manager, job_id, dest_id = _setup_job(case)
        connection = FakeDestination()

        _migration(store, manager, job_id)._prepare_mail_cache_identity()
        endpoint = manager._load_config(store.get_job(job_id)).endpoints["mail"]["dest"]
        _index_destination(store, job_id, endpoint, connection)
        assert connection.header_fetches == 1

        _migration(store, manager, job_id)._prepare_mail_cache_identity()
        endpoint = manager._load_config(store.get_job(job_id)).endpoints["mail"]["dest"]
        _index_destination(store, job_id, endpoint, connection)
        assert connection.header_fetches == 1

        account = store.get_account(dest_id)
        changed = {**account["config"], field: value}
        store.update_account_config(dest_id, account["name"], changed)
        _migration(store, manager, job_id)._prepare_mail_cache_identity()

        assert store.get_mail_cache_items(job_id, "dest", "INBOX") == {}
        endpoint = manager._load_config(store.get_job(job_id)).endpoints["mail"]["dest"]
        _index_destination(store, job_id, endpoint, connection)
        assert connection.header_fetches == 2


def test_unchanged_or_password_only_saved_account_edits_keep_mail_cache(tmp_path):
    store, secretbox, manager, job_id, dest_id = _setup_job(tmp_path)
    connection = FakeDestination()

    _migration(store, manager, job_id)._prepare_mail_cache_identity()
    endpoint = manager._load_config(store.get_job(job_id)).endpoints["mail"]["dest"]
    _index_destination(store, job_id, endpoint, connection)
    identity = store.get_job(job_id)["mail_cache_identity"]

    _migration(store, manager, job_id)._prepare_mail_cache_identity()
    endpoint = manager._load_config(store.get_job(job_id)).endpoints["mail"]["dest"]
    _index_destination(store, job_id, endpoint, connection)
    assert connection.header_fetches == 1

    store.update_account_secrets(dest_id, secretbox.encrypt({"password": "new-dest-pass"}))
    _migration(store, manager, job_id)._prepare_mail_cache_identity()
    endpoint = manager._load_config(store.get_job(job_id)).endpoints["mail"]["dest"]
    _index_destination(store, job_id, endpoint, connection)

    assert store.get_job(job_id)["mail_cache_identity"] == identity
    assert connection.header_fetches == 1
    assert "new-dest-pass" not in identity
