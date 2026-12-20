from email import message_from_bytes
from email.header import decode_header, make_header
from hashlib import sha256

import pytest

from tests.live.accounts import load_accounts
from tests.live.corpus import CORPUS, LARGE_BODY_BYTES, _make_corpus
from tests.live.provider import imap_client, proton_endpoint
from tests.live.seed import _seed_gmail


def test_live_corpus_is_stable_and_has_message_hashes():
    first = _make_corpus()
    second = _make_corpus()

    assert len(first) == len(second) == 25
    assert [(item.message_id, item.sha256) for item in first] == [
        (item.message_id, item.sha256) for item in second
    ]
    assert all(item.sha256 == sha256(item.raw).hexdigest() for item in first)
    assert [item.message_id for item in first] == [
        f"<es-live-{number:03d}@emailsync.test>" for number in range(1, 26)
    ]
    assert [item.message_id for item in CORPUS] == [item.message_id for item in first]


def test_live_corpus_covers_required_content_and_placement():
    by_id = {item.number: item for item in CORPUS}

    assert {item.date.year for item in CORPUS} == set(range(2015, 2027))
    assert {"Projects", "Projects/2026", "Receipts", "Ünïcode Földer"} <= {
        folder for item in CORPUS for folder in item.expected_folders
    }
    assert by_id[13].expected_folders == ("INBOX", "Projects/2026")
    assert by_id[3].expected_gmail_labels == ("Projects",)
    assert by_id[13].expected_gmail_labels == ("Projects/2026",)
    assert by_id[14].archived_only
    assert by_id[14].expected_gmail_labels == ()
    assert by_id[1].expected_flags == (r"\Seen",)
    assert by_id[2].expected_flags == (r"\Flagged",)
    assert by_id[5].expected_flags == (r"\Answered",)
    assert by_id[7].in_reply_to == by_id[6].message_id
    assert by_id[9].references == (by_id[6].message_id, by_id[7].message_id, by_id[8].message_id)
    assert len(by_id[11].raw) >= LARGE_BODY_BYTES

    raw = {item.kind: item.raw for item in CORPUS}
    assert b"multipart/alternative" in raw["alternative"]
    pdf_message = message_from_bytes(raw["pdf"])
    pdf_part = next(part for part in pdf_message.walk() if part.get_filename() == "live-sample.pdf")
    assert b"%PDF-" in pdf_part.get_payload(decode=True)
    assert b"\x00\xff" in pdf_part.get_payload(decode=True)
    assert b"Content-ID: <es-live-inline-004@emailsync.test>" in raw["inline"]
    assert b"=?utf-8?" in raw["unicode"].lower()
    unicode_message = message_from_bytes(raw["unicode"])
    assert "🚀" in str(make_header(decode_header(unicode_message["Subject"])))
    assert b"\xe3\x81\x93" in unicode_message.get_payload(decode=True)
    assert b"Subject:\r\n" in by_id[10].raw

    for item in CORPUS:
        parsed = message_from_bytes(item.raw)
        assert parsed["X-EmailSync-Live"] == "corpus-v1"
        assert parsed["Message-ID"] == item.message_id
        assert parsed["From"].endswith("@example.com")
        assert parsed["To"].endswith("@example.com")


def test_gmail_seeder_reuses_existing_all_mail_message_and_repairs_labels():
    class Client:
        def __init__(self, exists):
            self.exists = exists
            self.folder = ""
            self.calls = []

        def select_folder(self, folder):
            self.folder = folder

        def search(self, _criteria):
            return [42] if self.folder == "[Gmail]/All Mail" and self.exists else []

        def append(self, folder, *_args, **_kwargs):
            self.calls.append(("append", folder))
            self.exists = True

        def add_gmail_labels(self, uids, labels, **_kwargs):
            self.calls.append(("add", uids, labels))

        def remove_gmail_labels(self, uids, labels, **_kwargs):
            self.calls.append(("remove", uids, labels))

    client = Client(exists=True)
    spec = next(item for item in CORPUS if item.folder == "Receipts")
    assert _seed_gmail(client, spec) == 0
    assert ("append", "INBOX") not in client.calls
    assert ("remove", [42], ["\\Inbox"]) in client.calls
    assert ("add", [42], ["Receipts"]) in client.calls

    fresh_client = Client(exists=False)
    assert _seed_gmail(fresh_client, spec) == 1
    assert fresh_client.calls.count(("append", "INBOX")) == 1
    assert ("remove", [42], ["\\Inbox"]) in fresh_client.calls

    inbox_client = Client(exists=True)
    inbox_spec = next(item for item in CORPUS if item.folder == "INBOX" and not item.labels)
    assert _seed_gmail(inbox_client, inbox_spec) == 0
    assert ("add", [42], ["\\Inbox"]) in inbox_client.calls

    archived_client = Client(exists=True)
    archived = next(item for item in CORPUS if item.archived_only)
    assert _seed_gmail(archived_client, archived) == 0
    assert ("remove", [42], ["\\Inbox"]) in archived_client.calls


def test_live_gmail_requires_user_and_accepts_oauth_or_app_password(tmp_path):
    env_path = tmp_path / ".env.live"
    partial_oauth = load_accounts(
        {
            "EMAILSYNC_LIVE_GMAIL_USER": "test@example.com",
            "EMAILSYNC_LIVE_GMAIL_CLIENT_ID": "client-id",
            "EMAILSYNC_LIVE_GMAIL_REFRESH_TOKEN": "refresh-token",
        },
        env_path=env_path,
    )
    oauth = load_accounts(
        {
            "EMAILSYNC_LIVE_GMAIL_USER": "test@example.com",
            "EMAILSYNC_LIVE_GMAIL_CLIENT_ID": "client-id",
            "EMAILSYNC_LIVE_GMAIL_CLIENT_SECRET": "client-secret",
            "EMAILSYNC_LIVE_GMAIL_REFRESH_TOKEN": "refresh-token",
        },
        env_path=env_path,
    )
    app_password = load_accounts(
        {
            "EMAILSYNC_LIVE_GMAIL_USER": "test@example.com",
            "EMAILSYNC_LIVE_GMAIL_APP_PASSWORD": "app-password",
        },
        env_path=env_path,
    )

    assert not partial_oauth.gmail_oauth_ready and not partial_oauth.gmail_ready
    assert oauth.gmail_oauth_ready and oauth.gmail_ready
    assert app_password.gmail_ready and not app_password.gmail_oauth_ready


def test_live_env_file_is_overridden_by_process_environment(tmp_path):
    env_file = tmp_path / ".env.live"
    env_file.write_text(
        "EMAILSYNC_LIVE_GMAIL_USER=file-user\n"
        "EMAILSYNC_LIVE_GMAIL_CLIENT_ID=file-client\n"
        "EMAILSYNC_LIVE_GMAIL_APP_PASSWORD=file-password\n"
        "EMAILSYNC_LIVE_PROTON_BRIDGE_PORT=2143\n",
        encoding="utf-8",
    )

    accounts = load_accounts(
        {
            "EMAILSYNC_LIVE_GMAIL_USER": "environment-user",
            "EMAILSYNC_LIVE_GMAIL_CLIENT_ID": "environment-client",
            "EMAILSYNC_LIVE_PROTON_BRIDGE_HOST": "127.0.0.2",
        },
        env_path=env_file,
    )

    assert accounts.gmail_user == "environment-user"
    assert accounts.gmail_client_id == "environment-client"
    assert accounts.gmail_refresh_token == ""
    assert accounts.gmail_app_password == "file-password"
    assert accounts.proton_bridge_host == "127.0.0.2"
    assert accounts.proton_bridge_port == 2143
    assert accounts.imap_host == "127.0.0.1"


def test_live_env_defaults_use_loopback_bridge_and_local_greenmail(tmp_path):
    accounts = load_accounts({}, env_path=tmp_path / ".env.live")
    assert accounts.proton_bridge_host == "127.0.0.1"
    assert accounts.proton_bridge_port == 1143
    assert accounts.imap_host == "127.0.0.1"
    assert accounts.imap_port == 3143


def test_unverified_proton_tls_and_generic_imap_are_restricted_to_loopback(tmp_path):
    local_proton = proton_endpoint(
        load_accounts(
            {
                "EMAILSYNC_LIVE_PROTON_USER": "bridge-user",
                "EMAILSYNC_LIVE_PROTON_BRIDGE_PASSWORD": "bridge-password",
            },
            env_path=tmp_path / ".env.live",
        )
    )
    assert local_proton.insecure_tls is True

    remote_proton = load_accounts(
        {
            "EMAILSYNC_LIVE_PROTON_USER": "bridge-user",
            "EMAILSYNC_LIVE_PROTON_BRIDGE_PASSWORD": "bridge-password",
            "EMAILSYNC_LIVE_PROTON_BRIDGE_HOST": "bridge.example.test",
        },
        env_path=tmp_path / ".env.live",
    )
    with pytest.raises(ValueError, match="loopback"):
        proton_endpoint(remote_proton)

    with pytest.raises(ValueError, match="loopback"):
        with imap_client(
            "imap",
            load_accounts({"EMAILSYNC_LIVE_IMAP_HOST": "imap.example.test"}, env_path=tmp_path / ".env.live"),
            tmp_path / "generic",
        ):
            pass
