from datetime import UTC, datetime
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
from uuid import uuid4

import pytest
from imapclient import IMAPClient
from imapclient.imap_utf7 import decode as decode_imap_utf7

from emailsync.mail.source import ImapSource
from emailsync.options import Options
from tests.live.accounts import LiveAccounts, load_accounts
from tests.live.corpus import CORPUS, CORPUS_VERSION
from tests.live.provider import (
    GMAIL_IMAP_HOST,
    GMAIL_IMAP_PORT,
    gmail_endpoint,
    imap_client,
    save_gmail_oauth_account,
)
from tests.live.seed import seed_corpus
from tests.live.support import (
    cleanup_stalwart_prefix,
    connection_test_client,
    fetch_message,
    gmail_options,
    message_sha256,
    migration_harness,
    require_port,
    stalwart_endpoint,
    target_folders_for_gmail,
    unique_prefix,
)

LIVE_ACCOUNTS = load_accounts()
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not LIVE_ACCOUNTS.gmail_ready,
        reason="Configure Gmail OAuth refresh-token or app-password credentials for live tests.",
    ),
]


@pytest.fixture
def seeded_gmail(tmp_path):
    seed_corpus("gmail", accounts=LIVE_ACCOUNTS, reset=True, work_dir=tmp_path / "reset-before")
    result = seed_corpus("gmail", accounts=LIVE_ACCOUNTS, work_dir=tmp_path / "seed")
    assert result.new_messages == len(CORPUS)
    try:
        yield
    finally:
        seed_corpus("gmail", accounts=LIVE_ACCOUNTS, reset=True, work_dir=tmp_path / "reset")


@pytest.fixture
def destination_prefix(tmp_path):
    require_port(10993)
    prefix = unique_prefix("gmail")
    try:
        yield prefix
    finally:
        cleanup_stalwart_prefix(prefix, tmp_path / "cleanup")


@pytest.fixture
def clean_gmail_corpus(tmp_path):
    seed_corpus("gmail", accounts=LIVE_ACCOUNTS, reset=True, work_dir=tmp_path / "reset-before")
    try:
        yield
    finally:
        seed_corpus("gmail", accounts=LIVE_ACCOUNTS, reset=True, work_dir=tmp_path / "reset-after")


@pytest.fixture
def seeded_stalwart_source(tmp_path):
    require_port(10993)
    endpoint = stalwart_endpoint()
    prefix = unique_prefix("stalwart-source")
    seed_corpus(
        "imap",
        accounts=LiveAccounts(),
        endpoint=endpoint,
        reset=True,
        work_dir=tmp_path / "reset-before",
        folder_prefix=prefix,
    )
    result = seed_corpus(
        "imap",
        accounts=LiveAccounts(),
        endpoint=endpoint,
        work_dir=tmp_path / "seed",
        folder_prefix=prefix,
    )
    assert result.new_messages == len(CORPUS)
    try:
        yield prefix
    finally:
        seed_corpus(
            "imap",
            accounts=LiveAccounts(),
            endpoint=endpoint,
            reset=True,
            work_dir=tmp_path / "reset-after",
            folder_prefix=prefix,
        )


def _fetch_from_client(client: IMAPClient, folder: str, message_id: str):
    client.select_folder(folder, readonly=True)
    uids = client.search(["HEADER", "Message-ID", message_id])
    if not uids:
        return None
    record = next(iter(client.fetch(uids, [b"RFC822", b"FLAGS"]).values()))
    flags = {
        flag.decode("ascii", "replace").lower() if isinstance(flag, bytes) else str(flag).lower()
        for flag in record.get(b"FLAGS", ())
    }
    return record[b"RFC822"], flags


def _run_gmail_copy(tmp_path, prefix, destination_kind="imap", **option_overrides):
    require_port(10993 if destination_kind == "imap" else 18080)
    destination = stalwart_endpoint(destination_kind)
    with gmail_endpoint(LIVE_ACCOUNTS, tmp_path / "gmail-token") as source:
        harness = migration_harness(
            tmp_path / "migration",
            source,
            destination,
            gmail_options(prefix, **option_overrides),
        )
        result = harness.run()
    return result, harness


def test_gmail_oauth_token_provider_connects_like_a_saved_google_account(tmp_path):
    if not LIVE_ACCOUNTS.gmail_oauth_ready:
        pytest.skip("Configure Gmail OAuth client ID and refresh token for GM-00.")
    client, store, secretbox = connection_test_client(tmp_path / "oauth-test-connection")
    account_id = save_gmail_oauth_account(store, secretbox, LIVE_ACCOUNTS)
    with client:
        response = client.post(
            "/api/test",
            json={"kind": "mail", "side": "source", "endpoint": {"type": "gmail", "account_id": account_id}},
        )
    assert response.status_code == 200
    assert response.json()["ok"] is True, response.json()["detail"]


def test_gmail_app_password_or_oauth_connects_and_bad_password_is_auth_error(tmp_path):
    client, store, secretbox = connection_test_client(tmp_path / "test-connection")
    if LIVE_ACCOUNTS.gmail_app_password:
        valid_endpoint = {
            "type": "gmail",
            "host": GMAIL_IMAP_HOST,
            "port": GMAIL_IMAP_PORT,
            "security": "ssl",
            "username": LIVE_ACCOUNTS.gmail_user,
            "password": LIVE_ACCOUNTS.gmail_app_password,
        }
    elif LIVE_ACCOUNTS.gmail_oauth_ready:
        account_id = save_gmail_oauth_account(store, secretbox, LIVE_ACCOUNTS)
        valid_endpoint = {"type": "gmail", "account_id": account_id}
    else:
        valid_endpoint = {
            "type": "gmail",
            "host": GMAIL_IMAP_HOST,
            "port": GMAIL_IMAP_PORT,
            "security": "ssl",
            "username": LIVE_ACCOUNTS.gmail_user,
            "password": LIVE_ACCOUNTS.gmail_app_password,
        }
    invalid_endpoint = {
        "type": "gmail",
        "host": GMAIL_IMAP_HOST,
        "port": GMAIL_IMAP_PORT,
        "security": "ssl",
        "username": LIVE_ACCOUNTS.gmail_user,
        "password": "not-a-valid-live-account-password",
    }
    with client:
        valid = client.post(
            "/api/test",
            json={"kind": "mail", "side": "source", "endpoint": valid_endpoint},
        )
        invalid = client.post(
            "/api/test",
            json={"kind": "mail", "side": "source", "endpoint": invalid_endpoint},
        )
    assert valid.status_code == 200 and valid.json()["ok"] is True, valid.json()["detail"]
    assert invalid.status_code == 200
    assert invalid.json()["ok"] is False
    assert "Login failed" in invalid.json()["detail"]


def test_gmail_load_folders_lists_corpus_labels_and_system_roles(seeded_gmail, tmp_path):
    with gmail_endpoint(LIVE_ACCOUNTS, tmp_path / "folder-account") as endpoint:
        source = ImapSource(endpoint, Options())
        try:
            source.connect()
            folders = source.folders()
            names = {folder.name for folder in folders}
            expected_labels = {label for spec in CORPUS for label in spec.expected_gmail_labels}
            assert expected_labels <= names
            assert any(folder.role == "inbox" for folder in folders)
            assert any(folder.role == "all" for folder in folders)
            system_folders = [
                folder for folder in folders if folder.name.startswith(("[Gmail]", "[Google Mail]"))
            ]
            assert system_folders
            role_flags = {
                "\\all": "all",
                "\\sent": "sent",
                "\\draft": "drafts",
                "\\drafts": "drafts",
                "\\trash": "trash",
                "\\spam": "junk",
                "\\junk": "junk",
                "\\flagged": "flagged",
                "\\important": "important",
            }
            for folder in system_folders:
                flags = {
                    value.decode("ascii", "replace").lower()
                    if isinstance(value, bytes)
                    else str(value).lower()
                    for value in folder.flags
                }
                for flag, role in role_flags.items():
                    if flag in flags:
                        assert folder.role == role
        finally:
            source.close()


@pytest.mark.parametrize("destination_kind", ("imap", "jmap"))
def test_gmail_dry_run_counts_corpus_without_destination_writes(
    seeded_gmail, destination_prefix, tmp_path, destination_kind
):
    result, harness = _run_gmail_copy(
        tmp_path,
        destination_prefix,
        destination_kind,
        dry_run=True,
    )

    assert result.status == "completed", result.error
    expected_copies = sum(len(target_folders_for_gmail(spec, destination_prefix)) for spec in CORPUS)
    assert harness.total == expected_copies
    assert harness.copied == 0
    with imap_client("imap", LiveAccounts(), tmp_path / "dest-check", stalwart_endpoint()) as client:
        folders = {str(folder) for _flags, _delimiter, folder in client.list_folders()}
        assert not any(destination_prefix in folder for folder in folders)


@pytest.mark.parametrize("destination_kind", ("imap", "jmap"))
def test_gmail_copy_preserves_folders_raw_bytes_and_flags(
    seeded_gmail, destination_prefix, tmp_path, destination_kind
):
    result, harness = _run_gmail_copy(tmp_path, destination_prefix, destination_kind)
    assert result.status == "completed", result.error
    expected_copies = sum(len(target_folders_for_gmail(spec, destination_prefix)) for spec in CORPUS)
    assert harness.copied == expected_copies
    with imap_client("imap", LiveAccounts(), tmp_path / "dest-check", stalwart_endpoint()) as client:
        for spec in CORPUS:
            for folder in target_folders_for_gmail(spec, destination_prefix):
                copied = _fetch_from_client(client, folder, spec.message_id)
                assert copied is not None, f"{spec.message_id} missing from {folder}"
                raw, flags = copied
                assert message_sha256(raw) == spec.sha256
                assert {flag.lower() for flag in spec.expected_flags} <= flags


def test_gmail_rerun_copies_nothing_and_creates_no_duplicates(seeded_gmail, destination_prefix, tmp_path):
    result, harness = _run_gmail_copy(tmp_path, destination_prefix)
    assert result.status == "completed", result.error
    second = harness.run()
    assert second.status == "completed", second.error
    assert harness.copied == 0

    with imap_client("imap", LiveAccounts(), tmp_path / "dest-check", stalwart_endpoint()) as client:
        for spec in CORPUS:
            for folder in target_folders_for_gmail(spec, destination_prefix):
                client.select_folder(folder, readonly=True)
                assert len(client.search(["HEADER", "Message-ID", spec.message_id])) == 1


def _new_marked_message(number: int) -> bytes:
    message = EmailMessage(policy=SMTP)
    message["Message-ID"] = f"<es-live-{number:03d}@emailsync.test>"
    message["Date"] = format_datetime(datetime(2026, 6, 1, tzinfo=UTC))
    message["From"] = "incremental@example.com"
    message["To"] = "recipient@example.com"
    message["Subject"] = "Incremental live message"
    message["X-EmailSync-Live"] = CORPUS_VERSION
    message.set_content("A deterministic incremental test message.")
    return message.as_bytes(policy=SMTP)


def test_gmail_incremental_copy_updates_one_new_message_flag_and_label(
    seeded_gmail, destination_prefix, tmp_path
):
    result, harness = _run_gmail_copy(tmp_path, destination_prefix)
    assert result.status == "completed", result.error

    first = CORPUS[0]
    with imap_client("gmail", LIVE_ACCOUNTS, tmp_path / "update-source") as client:
        client.select_folder("INBOX")
        uids = client.search(["HEADER", "Message-ID", first.message_id])
        assert uids
        client.add_flags(uids, ["\\Flagged"], silent=True)
        client.add_gmail_labels(uids, ["Receipts"], silent=True)
        client.append(
            "INBOX",
            _new_marked_message(26),
            msg_time=datetime(2026, 6, 1, tzinfo=UTC),
        )

    second = harness.run()
    assert second.status == "completed", second.error
    assert harness.copied == 1
    with imap_client("imap", LiveAccounts(), tmp_path / "dest-check", stalwart_endpoint()) as client:
        updated = _fetch_from_client(client, f"{destination_prefix}/Inbox", first.message_id)
        labeled = _fetch_from_client(client, f"{destination_prefix}/Receipts", first.message_id)
        new = _fetch_from_client(client, f"{destination_prefix}/Inbox", "<es-live-026@emailsync.test>")
    assert updated and "\\flagged" in updated[1]
    assert labeled and "\\flagged" in labeled[1]
    assert new is not None


def test_gmail_since_filter_limits_copy_to_newer_messages(seeded_gmail, destination_prefix, tmp_path):
    since = "2021-01-01"
    result, harness = _run_gmail_copy(tmp_path, destination_prefix, since=since)
    assert result.status == "completed", result.error
    expected = sum(spec.date.date().isoformat() >= since for spec in CORPUS)
    assert harness.total == expected
    with imap_client("imap", LiveAccounts(), tmp_path / "dest-check", stalwart_endpoint()) as client:
        for spec in CORPUS:
            should_exist = spec.date.date().isoformat() >= since
            for folder in target_folders_for_gmail(spec, destination_prefix):
                assert (_fetch_from_client(client, folder, spec.message_id) is not None) is should_exist


def test_gmail_large_message_arrives_intact(seeded_gmail, destination_prefix, tmp_path):
    result, _harness = _run_gmail_copy(tmp_path, destination_prefix)
    assert result.status == "completed", result.error
    spec = next(spec for spec in CORPUS if spec.kind == "large")
    copied = fetch_message(
        stalwart_endpoint(),
        f"{destination_prefix}/Receipts",
        spec.message_id,
        LiveAccounts(),
        tmp_path / "large-check",
    )
    assert copied is not None
    assert len(copied[0]) >= 5 * 1024 * 1024
    assert message_sha256(copied[0]) == spec.sha256


def test_gmail_unicode_folder_and_subject_arrive_intact(seeded_gmail, destination_prefix, tmp_path):
    result, _harness = _run_gmail_copy(tmp_path, destination_prefix)
    assert result.status == "completed", result.error
    subject_spec = next(spec for spec in CORPUS if spec.kind == "unicode")
    subject_copy = fetch_message(
        stalwart_endpoint(),
        f"{destination_prefix}/Receipts",
        subject_spec.message_id,
        LiveAccounts(),
        tmp_path / "unicode-subject-check",
    )
    folder_spec = next(spec for spec in CORPUS if spec.folder == "Ünïcode Földer")
    folder_copy = fetch_message(
        stalwart_endpoint(),
        f"{destination_prefix}/Ünïcode Földer",
        folder_spec.message_id,
        LiveAccounts(),
        tmp_path / "unicode-folder-check",
    )
    assert subject_copy is not None and folder_copy is not None
    parsed = message_from_bytes(subject_copy[0])
    subject = str(make_header(decode_header(parsed["Subject"])))
    body = parsed.get_payload(decode=True)
    assert "🚀" in subject
    assert b"\xe3\x81\x93" in body


def test_stalwart_to_gmail_creates_labels_and_reruns_idempotently(
    seeded_stalwart_source, clean_gmail_corpus, tmp_path
):
    source_prefix = seeded_stalwart_source
    source_endpoint = stalwart_endpoint()
    with imap_client("imap", LiveAccounts(), tmp_path / "source-list", source_endpoint) as client:
        names = {
            decode_imap_utf7(folder) if isinstance(folder, bytes) else str(folder)
            for _flags, _delimiter, folder in client.list_folders()
        }
    folder_map = {}
    for spec in CORPUS:
        for folder in spec.expected_folders:
            folder_map[f"{source_prefix}/{folder}"] = "INBOX" if folder.upper() == "INBOX" else folder
    options = Options(workers=1, verify=True, dedup_scope="account", folder_map=folder_map)
    options.exclude_folders = sorted(
        name for name in names if name != source_prefix and not name.startswith(source_prefix + "/")
    )
    with gmail_endpoint(LIVE_ACCOUNTS, tmp_path / "gmail-destination", endpoint_type="imap") as destination:
        harness = migration_harness(
            tmp_path / "migration",
            source_endpoint,
            destination,
            options,
            name="Stalwart to Gmail",
        )
        first = harness.run()
        assert first.status == "completed", first.error
        second = harness.run()
        assert second.status == "completed", second.error
        assert harness.copied == 0

    with imap_client("gmail", LIVE_ACCOUNTS, tmp_path / "gmail-check") as client:
        folders = {
            decode_imap_utf7(folder) if isinstance(folder, bytes) else str(folder)
            for _flags, _delimiter, folder in client.list_folders()
        }
        labels = {folder for spec in CORPUS for folder in spec.expected_folders if folder != "INBOX"}
        assert labels <= folders
        client.select_folder("[Gmail]/All Mail", readonly=True)
        for spec in CORPUS:
            assert client.search(["HEADER", "Message-ID", spec.message_id])


def test_gmail_two_way_copies_new_destination_message_and_reviews_deletion(
    seeded_gmail, destination_prefix, tmp_path
):
    options = gmail_options(
        destination_prefix,
        two_way=True,
        sync_interval_minutes=15,
        max_deletion_percent=100,
    )
    with gmail_endpoint(LIVE_ACCOUNTS, tmp_path / "gmail-source") as source:
        harness = migration_harness(
            tmp_path / "migration",
            source,
            stalwart_endpoint(),
            options,
            name="Gmail two-way",
        )
        initial = harness.run()
        assert initial.status == "completed", initial.error

        new_message_id = f"<es-live-two-way-{uuid4().hex}@emailsync.test>"
        message = EmailMessage(policy=SMTP)
        message["Message-ID"] = new_message_id
        message["Date"] = format_datetime(datetime.now(UTC))
        message["From"] = "two-way@example.com"
        message["To"] = "recipient@example.com"
        message["Subject"] = "Two-way copy-back"
        message["X-EmailSync-Live"] = CORPUS_VERSION
        message.set_content("A marked message for the two-way live test.")
        with imap_client("imap", LiveAccounts(), tmp_path / "dest-write", stalwart_endpoint()) as client:
            client.append(
                f"{destination_prefix}/Inbox",
                message.as_bytes(policy=SMTP),
                msg_time=datetime.now(UTC),
            )
        copied_back = harness.run()
        assert copied_back.status == "completed", copied_back.error
        with imap_client("gmail", LIVE_ACCOUNTS, tmp_path / "source-check") as client:
            client.select_folder("INBOX", readonly=True)
            assert client.search(["HEADER", "Message-ID", new_message_id])

        deletion_spec = CORPUS[0]
        with imap_client("imap", LiveAccounts(), tmp_path / "dest-delete", stalwart_endpoint()) as client:
            client.select_folder(f"{destination_prefix}/Inbox")
            uids = client.search(["HEADER", "Message-ID", deletion_spec.message_id])
            assert uids
            client.delete_messages(uids)
            client.expunge()
        harness.config.options.max_deletions = 0
        reviewed = harness.run()
        assert reviewed.status == "paused"
        assert harness.store.get_job(harness.job_id)["pending_deletions"]
