"""Migration helpers for isolated live-test folders on the local Stalwart instance."""

import socket
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from imapclient.imap_utf7 import decode as decode_imap_utf7

from emailsync.config import Settings
from emailsync.connectors.imap import ImapConnection
from emailsync.crypto import SecretBox
from emailsync.db import Store
from emailsync.jobs.control import RunControl
from emailsync.jobs.manager import JobManager
from emailsync.mail.pipeline import MailMigration
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.web.app import create_app
from tests.live.accounts import LiveAccounts
from tests.live.corpus import CORPUS
from tests.live.provider import imap_client

STALWART_USER = "alice@example.org"
STALWART_PASSWORD = "Vx7-quartz-Falcon-river"


def stalwart_endpoint(kind: str = "imap") -> Endpoint:
    if kind == "jmap":
        return Endpoint(
            "jmap",
            url="http://127.0.0.1:18080",
            username=STALWART_USER,
            password=STALWART_PASSWORD,
        )
    return Endpoint(
        "imap",
        host="127.0.0.1",
        port=10993,
        security="ssl",
        username=STALWART_USER,
        password=STALWART_PASSWORD,
        insecure_tls=True,
    )


def require_port(port: int) -> None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return
    except OSError:
        import pytest

        pytest.skip(f"Local integration service on 127.0.0.1:{port} is unavailable.")


def unique_prefix(case: str) -> str:
    return f"LiveTests/{case}/{uuid4().hex}"


def connection_test_client(work_dir: Path):
    work_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(work_dir, "live-test-key", 1, True, "WARNING")
    store = Store(settings.db_path)
    secretbox = SecretBox.from_settings(settings.secret_key, settings.data_dir)
    manager = JobManager(store, secretbox, settings)
    manager._schedule_once = lambda: None
    return TestClient(create_app(settings, store, manager)), store, secretbox


def gmail_options(prefix: str, **overrides) -> Options:
    folder_map = {r"\Inbox": f"{prefix}/Inbox"}
    for spec in CORPUS:
        for label in spec.expected_gmail_labels:
            folder_map[label] = f"{prefix}/{label}"
    options = Options(
        workers=1,
        verify=True,
        folder_map=folder_map,
        archive_target=f"{prefix}/Archive",
    )
    for key, value in overrides.items():
        setattr(options, key, value)
    return options


def generic_options(prefix: str, **overrides) -> Options:
    folder_map = {}
    for spec in CORPUS:
        for folder in spec.expected_folders:
            folder_map[folder] = f"{prefix}/{folder}"
    options = Options(workers=1, verify=True, folder_map=folder_map)
    for key, value in overrides.items():
        setattr(options, key, value)
    return options


@dataclass
class MigrationHarness:
    store: Store
    job_id: int
    config: JobConfig

    def run(self):
        migration = MailMigration(self.store, self.job_id, self.config, RunControl())
        return migration.run()

    @property
    def copied(self) -> int:
        return sum(int(task.get("copied") or 0) for task in self.store.get_tasks(self.job_id))

    @property
    def total(self) -> int:
        return sum(int(task.get("total") or 0) for task in self.store.get_tasks(self.job_id))


def migration_harness(
    tmp_path: Path,
    source: Endpoint,
    destination: Endpoint,
    options: Options,
    name: str = "Live provider migration",
) -> MigrationHarness:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = JobConfig(
        name,
        {
            "mail": {"source": source, "dest": destination},
            "contacts": {"source": None, "dest": None},
            "calendars": {"source": None, "dest": None},
        },
        options,
    )
    errors = config.validate()
    if errors:
        raise ValueError("; ".join(errors))
    store = Store(tmp_path / "email-sync.db")
    job_id = store.create_job(name, {}, None)
    return MigrationHarness(store, job_id, config)


def fetch_message(endpoint: Endpoint, folder: str, message_id: str, accounts: LiveAccounts, work_dir: Path):
    with imap_client("imap", accounts, work_dir, endpoint) as client:
        client.select_folder(folder, readonly=True)
        uids = client.search(["HEADER", "Message-ID", message_id])
        if not uids:
            return None
        record = next(iter(client.fetch(uids, [b"RFC822", b"FLAGS"]).values()))
        return record[b"RFC822"], tuple(
            flag.decode("ascii", "replace") if isinstance(flag, bytes) else str(flag)
            for flag in record.get(b"FLAGS", ())
        )


def cleanup_stalwart_prefix(prefix: str, work_dir: Path) -> None:
    cleanup_provider_prefix("imap", LiveAccounts(), prefix, work_dir, stalwart_endpoint())


def cleanup_provider_prefix(
    provider: str,
    accounts: LiveAccounts,
    prefix: str,
    work_dir: Path,
    endpoint: Endpoint | None = None,
) -> None:
    endpoint = endpoint or stalwart_endpoint()
    with imap_client(provider, accounts, work_dir, endpoint) as client:
        folders = {
            decode_imap_utf7(folder) if isinstance(folder, bytes) else str(folder)
            for _flags, _delimiter, folder in client.list_folders()
        }
        candidates = sorted(
            (folder for folder in folders if folder == prefix or folder.startswith(prefix + "/")),
            key=lambda value: (value.count("/"), value),
            reverse=True,
        )
        for folder in candidates:
            try:
                client.select_folder(folder)
                uids = client.search(["HEADER", "X-EmailSync-Live", "corpus-v1"])
                if uids:
                    client.delete_messages(uids)
                    client.expunge()
            except Exception:
                continue
        folders = {
            decode_imap_utf7(folder) if isinstance(folder, bytes) else str(folder)
            for _flags, _delimiter, folder in client.list_folders()
        }
        for folder in candidates:
            if folder not in folders:
                continue
            try:
                client.select_folder(folder, readonly=True)
                if not client.search(["ALL"]):
                    client.delete_folder(folder)
            except Exception:
                continue


def message_sha256(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def target_folders_for_gmail(spec, prefix: str) -> tuple[str, ...]:
    if spec.archived_only:
        return (f"{prefix}/Archive",)
    primary = "INBOX" if spec.folder.upper() == "INBOX" else spec.folder
    return tuple(dict.fromkeys((f"{prefix}/{primary}", *(f"{prefix}/{label}" for label in spec.labels))))


def target_folders_for_generic(spec, prefix: str) -> tuple[str, ...]:
    return tuple(f"{prefix}/{folder}" for folder in spec.expected_folders)


def connect_probe(endpoint: Endpoint) -> None:
    connection = ImapConnection(endpoint)
    try:
        connection.connect()
    finally:
        connection.close()
